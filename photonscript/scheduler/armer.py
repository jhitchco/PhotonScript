"""ARM state machine — hands-off nightly operation.

States:
  DISARMED       nothing scheduled
  ARMED          waiting for pre-config time (dusk - lead)
  RUNNING        sequence dispatched & started (NINA cools, waits for dark,
                 images; its own SafetyMonitor conditions are the backstop)
  PAUSED_UNSAFE  safety monitor went unsafe mid-night; sequence stopped;
                 waiting for safe-again (smart resume) or dawn (make safe)
  COMPLETE       night over — dawn_shutdown() has stopped the sequence,
                 warmed + dew-off'd every rig, parked, and verifies coolers
                 (never assume NINA's End area ran: an all-night-unsafe
                 night leaves the loop wedged in WaitUntilSafe — 2026-09-15
                 both coolers ran at 0°C all day)
  ERROR          dispatch or lint failure — human needed
  PAUSED_OPERATOR PS-64: paused from the dashboard. NINA #1's sequence was
                 stopped after its current sub (night_pause.py); tracking,
                 cooler and PHD2 keep running, nothing parks. Resume =
                 the mid-night re-dispatch of the remainder. In
                 ACTIVE_STATES: a night in progress for every gate.
  WATCHING       PS-136: a sideloaded night (PS-123) the armer did not
                 dispatch is running in NINA #1. The armer tracks it like an
                 armed night but NEVER loads, starts or re-dispatches:
                 unsafe pause / resume alerts, guiding watchdog on guided
                 targets, update refusal, events, and at the dawn shutdown
                 time a read-only check (park + coolers) and a summary
                 (watch_dawn_action). Ends at the end of the sequence or at
                 dawn (-> COMPLETE). Not in ACTIVE_STATES on purpose: the
                 auto-arm guard, sideload and calibration gates already treat
                 it as busy, and armer_guided_now (PS-93 recalibration
                 re-dispatch) must not see it.

Resilience:
  - State persists to <data_dir>/armer_state.json on every transition and is
    restored on startup, so a PhotonScript restart mid-night reattaches.
  - A weather pause is normally NINA's own: the night loop leaves SAFE_LOOP,
    parks and waits (WaitUntilSafe), then re-enters targets by itself. PS-77
    defense in depth: if the monitor has read unsafe for unsafe_stop_grace_s
    and NINA's tree still shows SAFE_LOOP running, the armer stops the
    sequence, stops guiding and parks (cooler kept on), and when it has been
    safe for safety_confirm_seconds it RE-DISPATCHES: the planner subtracts
    subs already accepted tonight, so only the remainder is re-run.
  - make_safe(): stop -> warm camera -> park mount via ninaAPI, used by every
    abort path and exposed as a dashboard button.

Arm with a recipe (PS-181): POST /api/arm {"recipe", "recipe_opts"} runs a
sideload recipe (TPoint mapping, tracking test, optics test) at pre-config:
the dispatch splices its one-shot test before tonight's night loop with the
sideload builder (routers/sideload.build_rc16_from, so the preview shows the
same sequence and lint), then loads and starts it like any night. A recipe
that will not build or lint falls back to the normal plan (one page). It
belongs to one night (cleared on disarm, a new arm and the dawn shutdown)
and is never in a re-dispatch once it started (unsafe resume, PS-64
resume, PS-143 restart): PS-183 reads NINA's state first and re-includes a
dispatched recipe whose test never started.

Transitions send Pushover notifications. Re-arm daily is manual (v1).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from photonscript.scheduler.guiding_alerts import GuidingAlertGate
from photonscript.shared.guider import label as guider_label
from photonscript.shared.guider import name_matches as guider_name_matches
from photonscript.shared.guider import uses_phd2
from photonscript.shared.pushover import notify, record

logger = logging.getLogger(__name__)

TICK_SECONDS = 30
RESUME_MIN_REMAINING_MIN = 40  # don't resume with < this much dark left
# PS-64: paused by the operator (Pause button); a night in progress.
PAUSE_STATE = "PAUSED_OPERATOR"
ACTIVE_STATES = ("ARMED", "RUNNING", "PAUSED_UNSAFE", PAUSE_STATE)
# PS-136: watching a sideloaded night. LIVE_STATES = the tick loop runs.
WATCH_STATE = "WATCHING"
LIVE_STATES = ACTIVE_STATES + (WATCH_STATE,)
WATCH_FROM_STATES = ("DISARMED", "COMPLETE", "ERROR")  # watch may start from
WATCH_END_IDLE_TICKS = 3   # NINA #1 idle this many ticks running = sequence over
WATCH_DETECT_SECONDS = 60  # auto-adopt poll while the armer is idle

# PS-66: the unguided mode is "unguided" (Paramount MX, TPoint + ProTrack).
# "encoders" was its old name and stays accepted everywhere a mode comes in
# (arm, POST /api/arm, a persisted armer_state.json, auto-arm).
GUIDING_MODE_ALIASES = {"guided": "guided", "unguided": "unguided",
                        "encoders": "unguided"}


def _iso(dt: datetime) -> str:
    """Naive UTC -> '2026-10-07T04:00:00Z' (PS-143 records)."""
    return dt.replace(microsecond=0).isoformat() + "Z"


def is_direct_guider(name) -> bool:
    """PS-66: NINA's built-in Direct Guider (dithers by pulsing the mount,
    no guide camera). Matches its Name / DisplayName / DeviceId loosely."""
    s = "".join(ch for ch in str(name or "").lower() if ch.isalnum())
    return "directguider" in s


def norm_guiding_mode(value) -> str | None:
    """'guided' | 'unguided' for a known mode name (case-insensitive,
    'encoders' -> 'unguided'), else None (= the config default)."""
    if not isinstance(value, str):
        return None
    return GUIDING_MODE_ALIASES.get(value.strip().lower())

# ninaAPI endpoint candidates (paths vary slightly across plugin versions;
# we try in order until one doesn't 404)
NINA_PATHS = {
    "sequence_load": ["/sequence/load"],
    "sequence_start": ["/sequence/start"],
    "sequence_stop": ["/sequence/stop"],
    "sequence_json": ["/sequence/json"],
    "sequence_state": ["/sequence/state", "/sequence/json"],   # 1013 restart race
    "safety": ["/equipment/safetymonitor/info"],
    "guider": ["/equipment/guider/info"],
    "mount_park": ["/equipment/mount/park"],
    "mount_info": ["/equipment/mount/info"],
    "camera_info": ["/equipment/camera/info"],   # PS-64 pause wait
    "camera_warm": ["/equipment/camera/warm"],
    "mount_connect": ["/equipment/mount/connect"],
    # PS-238: only when a park was undone (park sticks): NINA #1 lets go of
    # the mount so its auto-reconnect cannot unpark it again
    "mount_disconnect": ["/equipment/mount/disconnect"],
    "camera_connect": ["/equipment/camera/connect"],
    "guider_start": ["/equipment/guider/start"],
    "guider_stop": ["/equipment/guider/stop"],
    # 2026-10-13 unguided guard: the guider only, never the mount / camera
    "guider_disconnect": ["/equipment/guider/disconnect"],
    "event_history": ["/event-history"],
}

# 2026-10-13 restart race: ninaAPI's /sequence/stop only asks NINA to stop;
# its sequence reports RUNNING (and /sequence/load + /sequence/start answer
# "Sequence is already running") until it has wound down. A re-dispatch
# therefore waits for NINA #1 to read not running after the stop (bounded:
# a long sub plus a margin), and a load/start that still answers "already
# running" is stopped again and retried with a backoff before it fails.
STOP_IDLE_POLL_S = 3.0          # NINA #1 sequence-state poll after a stop
STOP_IDLE_MAX_WAIT_S = 600.0    # wait at most this for NINA #1 to wind down
STOP_RESEND_S = 30.0            # re-send the stop this often while it runs
STOP_UNREADABLE_POLLS = 3       # an unreadable state this many polls = go on
DISPATCH_BUSY_BACKOFF_S = (5.0, 15.0, 30.0)   # retries after "already running"
DISPATCH_BUSY_RETRY_WAIT_S = 120.0            # idle wait before each retry


def _sequence_busy(detail) -> bool:
    """True when a ninaAPI error says a sequence is still running."""
    return "already running" in str(detail or "").lower()


async def _armer_sleep(seconds: float) -> None:
    """asyncio.sleep, a seam the offline tests replace."""
    await asyncio.sleep(seconds)

# Guiding watchdog escalation ladder (in TICK_SECONDS units, once past the
# config grace window). A "working" state (calibrating/looping/settling) is
# tolerated briefly to avoid false-firing on a normal dither settle; a hard
# idle/stopped state trips on the first tick.
GUIDING_WORKING_WARN_TICKS = 4      # ~2 min stuck calibrating/looping -> warn
GUIDING_RECOVER_AFTER_TICKS = 6     # ~3 min unlocked -> one auto guider restart
GUIDING_ESCALATE_AFTER_TICKS = 10   # ~5 min unlocked -> priority escalation
SAFETY_NONE_ALERT_TICKS = 6         # ~3 min of an unreadable safety monitor -> alert
# Safety dropout grace (2026-10-16): an UNREADABLE safety read (ninaAPI error
# or timeout, monitor reported not Connected) is a dropout. Inside
# safety_dropout_grace_s it changes nothing (as before: unreadable never
# paused); past it, with at least SAFETY_DROPOUT_MIN_READS unreadable reads
# in a row, one push says so, and only with safety_dropout_action "unsafe"
# (opt-in; default "alert") is it treated as UNSAFE (the normal unsafe path). A real reported unsafe (Connected and
# IsSafe false) never waits for this. Unreadable reads further apart than
# SAFETY_DROPOUT_GAP_S start a new episode (no carry-over between nights).
SAFETY_DROPOUT_MIN_READS = 2
SAFETY_DROPOUT_GAP_S = 300

# PS-144 dusk focus-offset calibration (focus_calibration_tonight): rich,
# uncrowded fields in order of preference; the first one FOCUS_CAL_ALT_LO to
# _HI deg up at dusk is used, else the highest. NGC 7789 first (autumn).
FOCUS_CAL_FIELDS = (("NGC 7789", 23.957, 56.72), ("M52", 23.405, 61.59),
                    ("NGC 663", 1.77, 61.23), ("M37", 5.872, 32.55),
                    ("M35", 6.151, 24.33), ("M67", 8.856, 11.81),
                    ("M11", 18.851, -6.27))
FOCUS_CAL_FILTERS = ("L", "Ha", "L", "OIII", "L", "SII", "L")
FOCUS_CAL_MAX_AFS = 18   # cap on AF runs in one calibration (Jeremy 2026-11-27: 10; 2026-11-28: 18, "get focusing done first")
_FOCUS_CAL_NAMES = {"l": "L", "lum": "L", "luminance": "L", "ha": "Ha",
                    "h": "Ha", "oiii": "OIII", "o": "OIII", "sii": "SII",
                    "s": "SII", "r": "R", "g": "G", "b": "B"}


def focus_cal_filters(raw: str) -> list:
    """The calibration AF order from focus_calibration_filters: known names
    only (case-insensitive), starting and ending on L, at most
    FOCUS_CAL_MAX_AFS runs. Empty or nothing usable = FOCUS_CAL_FILTERS."""
    names = [_FOCUS_CAL_NAMES[n.strip().lower()]
             for n in str(raw or "").split(",")
             if n.strip().lower() in _FOCUS_CAL_NAMES]
    if not any(n != "L" for n in names):
        return list(FOCUS_CAL_FILTERS)
    if names[0] != "L":
        names.insert(0, "L")
    if names[-1] != "L":
        names.append("L")
    if len(names) > FOCUS_CAL_MAX_AFS:
        names = names[:FOCUS_CAL_MAX_AFS - 1]
        if names[-1] == "L":
            names = names[:-1]
        names.append("L")
    return names
FOCUS_CAL_ALT_LO, FOCUS_CAL_ALT_HI = 40.0, 70.0


def _active_projects() -> list:
    from photonscript.scheduler.app import get_store
    return [p for p in get_store().projects.values() if p.active]


def goals_fingerprint() -> str | None:
    """A hash of the active stored goals (2026-10-26): the plan records the
    one it was built from, and a goal patched later re-plans the evening.
    None when the store is unavailable. completion_pct is left out: the
    planner writes it on every run."""
    import hashlib
    try:
        rows = sorted((json.dumps(p.model_dump(mode="json",
                                               exclude={"completion_pct"}),
                                  sort_keys=True, default=str)
                       for p in _active_projects()))
    except Exception:  # noqa: BLE001
        return None
    return hashlib.sha1("|".join(rows).encode()).hexdigest()[:12]


class Armer:
    def __init__(self, config):
        self.config = config
        self._mount_link_mem: dict = {}      # PS-322: restart / page once a night
        self._mount_hold_until = None        # PS-322: pre-config waits for the mount
        self._mount_lost: dict = {}          # PS-322: the mount dropped mid-night
        self.state = "DISARMED"
        self.last_raw = None
        self.detail = ""
        self.plan: dict = {}
        self.sequence_path: Path | None = None
        self.guiding_override: str | None = None  # "guided" | "unguided" | None
        # 2026-10-16: who armed this night ("manual" | "auto-evening" |
        # "auto-noon") and when (UTC ISO). Persisted; kept after a disarm.
        self.armed_by: str | None = None
        self.armed_at: str | None = None
        self._guiding_alerted = False  # once-per-episode "guided but not guiding"
        self._not_locked_ticks = 0     # consecutive watchdog ticks PHD2 not locked
        self._guiding_recovered = False  # auto guider-restart tried this episode
        self._guiding_escalated = False  # priority escalation sent this episode
        self._not_locked_since: datetime | None = None  # start of current streak
        self._guiding_gate = GuidingAlertGate(config)  # PS-66 flood collapse
        self._cooler_alerted: dict[str, bool] = {}  # per-rig cooler-nanny alert latch
        self._cooler_warm_since: dict[str, datetime] = {}  # per-rig first warm tick
        self._cooler_stuck_alerted: dict[str, bool] = {}   # per-rig "still warm" latch
        self._cooler_cmd_alerted: dict[str, bool] = {}     # per-rig "cool cmd failed" latch
        self._cooler_fight_alerted: dict[str, bool] = {}   # PS-154 per-rig mismatch latch
        self._guider_hold_logged = False  # PS-154 "restart held: mount parked" audit
        self._safety_none_ticks = 0    # consecutive ticks safety monitor unreadable
        self._safety_alerted = False   # safety-monitor-blind alert latch (episode)
        # safety dropout grace: first / last unreadable read of this episode,
        # how many in a row, and whether it outlasted the grace (pushed)
        self._dropout_since: datetime | None = None
        self._dropout_last: datetime | None = None
        self._dropout_reads = 0
        self._dropout_over = False
        self.shutdown: dict | None = None  # last dawn_shutdown record (UX chip)
        # PS-77 unsafe-stop episode: when the monitor first read unsafe, when
        # it first read safe again (confirm window), whether the armer had to
        # stop NINA itself (then resume = re-dispatch), and whether this
        # episode's stuck-imaging check is settled.
        self._unsafe_since: datetime | None = None
        self._safe_since: datetime | None = None
        self._unsafe_stopped = False
        self._unsafe_check_done = False
        self._unsafe_tree_misses = 0
        self._hotpix_tried: str | None = None   # PS-91: night of the last map try
        self._fallback_night: str | None = None  # PS-91/92: unguided fallback done
        # PS-197 dispatch gate: the last verdict (Arm card line) and a
        # pending "fell back to split" push
        self.last_gate: dict | None = None
        self._gate_alert: str | None = None
        self._tpcov_alert: str | None = None   # TPoint coverage push (once a night)
        self._tpcov_night: str | None = None
        self.guide_fallback_rec: dict | None = None  # PS-156: tonight's decision
        # PS-85: tonight's per-block guiding decisions (mode auto) that the
        # dispatch applies: {"night", "blocks": {"<target>|<filter>": {...}},
        # "redispatches"}
        self.block_decisions: dict = {}
        self._block_alerts: list[tuple] = []   # (target, text) after a dispatch
        self._recal_night: str | None = None  # PS-93: mid-night recalibration done
        self._cal_force: str | None = None     # PS-93: reason forcing the slot
        self._audit_task: asyncio.Task | None = None  # PS-89: audit at arm
        self._thesky_task: asyncio.Task | None = None  # PS-104: TheSky audit
        self._tune_night: str | None = None    # PS-90: pre-dusk tune done
        self._tune_note: str | None = None
        self.guider_name: str | None = None  # PS-66: NINA's guider at arm
        self._ug_state: dict | None = None    # 2026-10-13 unguided guard, per night
        self.watch: dict | None = None        # PS-136: the watched sideload
        self._watch_declined: str | None = None  # PS-136: sideload "t" stopped by hand
        self.last_validation: dict | None = None  # PS-132 check in dispatch_raw
        self._nina2_task: asyncio.Task | None = None  # PS-139 NINA #2 mount check
        self.pause_info: dict | None = None        # PS-64: the operator pause
        self._pause_task: asyncio.Task | None = None
        self.last_restart: dict | None = None      # PS-143: last restart result
        self.last_dispatch_targets: list[str] = []  # PS-143: names in the push
        # 2026-11-05: a (re-)dispatch in flight (NINA watchdog idle check)
        self.dispatch_started_at: datetime | None = None
        self.dispatch_ended_at: datetime | None = None
        # PS-238: the post-park re-read (park sticks) and its last result
        self._park_stick_task: asyncio.Task | None = None
        self.park_stick: dict | None = None
        # PS-152: tonight's dusk focus calibration (PS-144) once dispatched:
        # {"night", "container", "status": "dispatched" | "done", "field"}
        self.focus_cal: dict | None = None
        # PS-181: the arm's recipe for one night: {"id", "label", "opts",
        # "night", "status": "armed" | "dispatched" | "done" | "fallback",
        # "container", "sequence", "field", "detail"}
        self.recipe: dict | None = None
        self._recipe_pending: dict | None = None   # built into this dispatch
        self._recipe_alert: str | None = None      # fallback page, sent once
        self._apps_alerted: set = set()   # PS-170: (night, phase) paged
        # PS-15: the last Piggy-600 companion dispatch outcome: {"night",
        # "at", "state": dispatched | lint_refused | failed | error | skipped,
        # "detail", "sequence", "reason": arm | resume | restart}
        self.companion: dict | None = None
        self._task: asyncio.Task | None = None

    # -- persistence ----------------------------------------------------------

    @property
    def _state_path(self) -> Path:
        return Path(self.config.data_dir) / "armer_state.json"

    def _persist(self):
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps({
                "state": self.state, "detail": self.detail, "plan": self.plan,
                "last_raw": getattr(self, "last_raw", None),
                "guiding_override": getattr(self, "guiding_override", None),
                "armed_by": getattr(self, "armed_by", None),
                "armed_at": getattr(self, "armed_at", None),
                "shutdown": getattr(self, "shutdown", None),
                "sequence_path": str(self.sequence_path) if self.sequence_path else None,
                "unsafe_stopped": bool(getattr(self, "_unsafe_stopped", False)),
                "fallback_night": getattr(self, "_fallback_night", None),
                "guide_fallback": getattr(self, "guide_fallback_rec", None),
                "block_decisions": getattr(self, "block_decisions", None) or {},
                "recal_night": getattr(self, "_recal_night", None),
                "guider_name": getattr(self, "guider_name", None),
                "watch": getattr(self, "watch", None),
                "watch_declined": getattr(self, "_watch_declined", None),
                "pause": getattr(self, "pause_info", None),
                "focus_cal": getattr(self, "focus_cal", None),   # PS-152
                "recipe": getattr(self, "recipe", None),         # PS-181
                "companion": getattr(self, "companion", None),   # PS-15
                # 2026-10-14: the unguided guard's per-night state (episode,
                # action count, alert latches) survives a restart
                "unguided_guard": getattr(self, "_ug_state", None),
                "dispatch_gate": getattr(self, "last_gate", None),   # PS-197
                "tpoint_preflight": getattr(self, "tpoint_pf", None),
                "tpoint_override": bool(getattr(self, "tpoint_override", False)),
            }, indent=1), encoding="utf-8")
        except OSError as e:
            logger.error("Could not persist armer state: %s", e)

    # a lost dawn-shutdown verify is re-armed on restore only this soon after
    # the shutdown: later, a dusk-flats or capture-job cooler could be on on
    # purpose and the verify's warm retry would fight it (the app lifecycle
    # derives a lost verify read-only instead)
    RESUME_VERIFY_MAX_H = 3.0

    def _resume_shutdown_verify(self, now: datetime | None = None):
        """2026-10-26: a deploy at 12:55Z restarted the service 16 min after
        the 12:39Z dawn shutdown, before its cooler verify (due 17 min after
        it) ran; the verify task died with the process, "verify" stayed None
        and the PS-170 app stop was blocked all morning. On restore, a
        recent shutdown with no verify gets its verify scheduled again
        (whatever is left of the delay, at least 30 s). Returns the task or
        None. Never raises."""
        try:
            sh = self.shutdown
            if not isinstance(sh, dict) or sh.get("verify") is not None:
                return None
            at = datetime.fromisoformat(str(sh.get("at") or "").rstrip("Z"))
            now = now or datetime.utcnow()
            age = (now - at).total_seconds()
            if age < 0 or age > self.RESUME_VERIFY_MAX_H * 3600:
                return None
            loop = asyncio.get_running_loop()
        except Exception:  # noqa: BLE001 - no record / no loop: nothing to do
            return None
        delay = max(30, int(self._shutdown_verify_delay_s() - age))
        coro = (self._verify_watched(delay_s=delay) if sh.get("watched")
                else self._verify_shutdown(delay_s=delay))
        logger.info("Dawn-shutdown cooler verify was lost in a restart: "
                    "running it in %d s", delay)
        return loop.create_task(coro)

    def restore(self) -> bool:
        """Reattach to a night in progress after a restart. Returns True if resumed."""
        if not self._state_path.exists():
            return False
        try:
            saved = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return False
        # Keep the last dawn-shutdown record across restarts regardless of
        # state, so the dashboard chip survives a morning dashboard restart.
        self.shutdown = saved.get("shutdown")
        self._resume_shutdown_verify()
        self._watch_declined = saved.get("watch_declined")
        self.armed_by = saved.get("armed_by")
        self.armed_at = saved.get("armed_at")
        if saved.get("state") not in LIVE_STATES:
            return False
        dawn = saved.get("plan", {}).get("dawn_utc")
        if dawn:
            # The night is over once its dawn shutdown is due (PS-36: that is
            # after the dawn flat window, not astro dawn), so a restart during
            # the flat window still reattaches and still runs the shutdown.
            try:
                over_at = self._shutdown_due_at(saved.get("plan", {}))
            except Exception:  # noqa: BLE001
                over_at = datetime.fromisoformat(dawn.rstrip("Z"))
            if over_at < datetime.utcnow():
                return False  # that night is over
        self.state = saved["state"]
        self.detail = saved.get("detail", "") + " (restored after restart)"
        self.plan = saved.get("plan", {})
        # Preserve the armed guiding mode across restarts, so a mid-night
        # dashboard restart doesn't silently revert to the config default.
        self.guiding_override = norm_guiding_mode(saved.get("guiding_override"))
        self.sequence_path = (Path(saved["sequence_path"])
                              if saved.get("sequence_path") else None)
        # PS-77: an armer safety stop survives a restart, so the resume still
        # re-dispatches instead of waiting on a sequence that is not running.
        self._unsafe_stopped = bool(saved.get("unsafe_stopped", False))
        self._fallback_night = saved.get("fallback_night")
        self.guide_fallback_rec = saved.get("guide_fallback")   # PS-156
        bd = saved.get("block_decisions") or {}
        self.block_decisions = (bd if bd.get("night") == self.plan.get("night_of")
                                else {})
        self._recal_night = saved.get("recal_night")
        self.guider_name = saved.get("guider_name")
        self.watch = saved.get("watch")  # PS-136: a watched night reattaches too
        self.pause_info = saved.get("pause")  # PS-64
        self.focus_cal = saved.get("focus_cal")  # PS-152
        self.recipe = saved.get("recipe")        # PS-181
        self.companion = saved.get("companion")  # PS-15
        ug = saved.get("unguided_guard")
        if isinstance(ug, dict) and ug.get("night") == self.plan.get("night_of"):
            self._ug_state = ug
        pf = saved.get("tpoint_preflight")   # 2026-10-16
        same = isinstance(pf, dict) and pf.get("night") == self.plan.get("night_of")
        self.tpoint_pf = pf if same else None
        self.tpoint_override = bool(saved.get("tpoint_override")) and same
        lg = saved.get("dispatch_gate")   # PS-197: the Arm card line
        self.last_gate = (lg if isinstance(lg, dict)
                          and lg.get("night") == self.plan.get("night_of")
                          else None)
        # 2026-10-14: a settled operator pause belongs to the operator (a
        # TPoint run in TheSky, polar alignment in SharpCap): the restore
        # sends NO device command. No connect-all, no unguided guard, and
        # (as for every restore) no make_safe, park, warm, cooler change or
        # sequence load. The paused tick carries on as before the restart.
        quiet = (self.state == PAUSE_STATE
                 and (self.pause_info or {}).get("phase") == "paused")
        self._task = asyncio.create_task(self._run())
        if (self.state == PAUSE_STATE
                and (self.pause_info or {}).get("phase") == "stopping"):
            # restarted while waiting for the sub to end: finish the stop
            self._pause_task = asyncio.create_task(self._finish_pause())
        elif (self.state == PAUSE_STATE
              and (self.pause_info or {}).get("phase") == "resuming"):
            # restarted mid re-dispatch: NINA #1 was already stopped; stay
            # paused, the operator presses Resume (or Restart) again
            p = self.pause_info
            p["phase"] = "paused"
            p.pop("resume", None)
            p.pop("restart", None)
            self.detail = ("Paused: a Resume / Restart re-dispatch was "
                           "interrupted by a PhotonScript restart; Resume again")
        logger.info("Armer restored: %s for %s", self.state,
                    self.plan.get("night_of"))
        if quiet:
            ur = self._note_update_restored()
            logger.info("Restored a settled operator pause%s: no device "
                        "commands (connect-all and the unguided guard skipped)",
                        " after an update restart" if ur else "")
            asyncio.create_task(notify(
                self.config, "PhotonScript restarted"
                + (" for an update" if ur else "")
                + " while paused by the operator: still PAUSED, nothing was "
                "connected, parked, warmed or loaded. Resume when ready (it "
                "re-plans from now on the running code).",
                title="PhotonScript restored", kind="info"))
            return True
        # Reconnect everything (esp. safety) after a restart so equipment that
        # dropped while we were down comes back without waiting for the next
        # sequence phase. Connect-only; safety still gates imaging.
        if getattr(self.config, "connect_all_on_arm", True):
            asyncio.create_task(self.connect_all_rigs())
        if self.state != WATCH_STATE:
            # 2026-10-13: a restart re-checks the unguided guard too
            asyncio.create_task(self._unguided_guard("restore"))
        asyncio.create_task(notify(
            self.config, f"PhotonScript restarted mid-night — reattached in "
            f"state {self.state}.", title="PhotonScript restored", kind="info"))
        return True

    def _note_update_restored(self) -> dict | None:
        """restore(): close the update_restart mark prepare_update_restart
        left on the pause (None when there is none)."""
        p = self.pause_info if isinstance(self.pause_info, dict) else None
        ur = (p or {}).get("update_restart")
        if not isinstance(ur, dict):
            return None
        now = datetime.utcnow()
        try:
            from photonscript.shared.version import repo_version
            ur["restored_on"] = repo_version()
        except Exception:  # noqa: BLE001
            pass
        ur["restored"] = _iso(now)
        # closed: a later plain restart is not reported as an update
        p["update_restarted"] = p.pop("update_restart")
        self._persist()
        self._pause_event("update_restored",
                          "restarted for an update: still paused, no device "
                          "commands", now, version=ur.get("restored_on"))
        return ur

    def _set_state(self, state: str, detail: str = ""):
        prev = self.state
        self.state = state
        if detail:
            self.detail = detail
        self._persist()
        if prev != state:
            self._ledger(f"state {prev} -> {state}")

    def _ledger_hourly(self, now: datetime) -> None:
        """Settings ledger: one snapshot every settings_ledger_interval_min
        while a night runs (stored only when something changed)."""
        try:
            from photonscript.scheduler.settings_ledger import hourly_due
            # 2026-11-29: one more at astro dusk, once per night, so the
            # camera rules (judged only once imaging) are checked as imaging
            # starts, not up to an hour after the pre-config dispatch.
            night = self.plan.get("night_of")
            try:
                dusk = datetime.fromisoformat(str(self.plan.get("dusk_utc")).rstrip("Z"))
            except (TypeError, ValueError):
                dusk = None
            if (dusk and night and now >= dusk
                    and getattr(self, "_ledger_dusk_night", None) != night):
                self._ledger_dusk_night = night
                self._ledger("imaging start (dusk)")
                return
            if hourly_due(self.config, getattr(self, "_ledger_last", None), now):
                self._ledger("hourly")
        except Exception as e:  # noqa: BLE001
            logger.debug("settings ledger hourly check failed: %s", e)

    async def _focuser_guard_preconfig(self, now: datetime) -> None:
        """Focuser position-loss guard at pre-config (detection and the
        push only, nothing is moved). Never raises, at most ~60 s."""
        try:
            from photonscript.scheduler import focuser_guard
            await asyncio.wait_for(
                focuser_guard.check(self.config, self, now=now, phase="preconfig"), 60)
        except Exception as e:  # noqa: BLE001
            logger.debug("focuser guard pre-config check failed: %s", e)

    def _ledger(self, reason: str) -> None:
        """Settings ledger snapshot in the background (read only; never
        blocks, never raises). Off unless settings_ledger_enabled."""
        try:
            from photonscript.scheduler import settings_ledger
            if settings_ledger.request(self.config, reason, str(self.state or "")):
                self._ledger_last = datetime.utcnow()
        except Exception as e:  # noqa: BLE001
            logger.debug("settings ledger request failed: %s", e)

    # -- public API ------------------------------------------------------------

    def status(self) -> dict:
        # When the cooler + dew heater turn ON: cool_lead minutes before astro
        # dusk. Surfaced so the dashboard can show a live countdown to it.
        cool_lead = int(getattr(self.config, "cool_lead_minutes", 30))
        cooler_on_utc = None
        dusk = self.plan.get("dusk_utc")
        if dusk:
            try:
                cooler_on_utc = (datetime.fromisoformat(dusk.rstrip("Z"))
                                 - timedelta(minutes=cool_lead)).isoformat() + "Z"
            except Exception:  # noqa: BLE001
                cooler_on_utc = None
        return {"state": self.state, "detail": self.detail,
                "guiding": "guided" if self._use_guiding() else "unguided",
                "armed_by": getattr(self, "armed_by", None),
                "armed_at": getattr(self, "armed_at", None),
                "manual_disarm": self._manual_disarm_status(),
                "night_of": self.plan.get("night_of"),
                "preconfig_utc": self.plan.get("preconfig_utc"),
                "dusk_utc": self.plan.get("dusk_utc"),
                "dawn_utc": self.plan.get("dawn_utc"),
                "shutdown_due_utc": self._shutdown_due_iso(),
                "cool_lead_min": cool_lead,
                "cooler_on_utc": cooler_on_utc,
                "shutdown": getattr(self, "shutdown", None),
                "watch": (getattr(self, "watch", None)
                          if self.state == WATCH_STATE else None),
                "nina2_mount": self._nina2_mount_status(),
                "pause": (getattr(self, "pause_info", None)
                          if self.state == PAUSE_STATE else None),   # PS-64
                "restart": self._restart_status(),                  # PS-143
                "recipe": self._recipe_tonight(),                   # PS-181
                "noon_arm": self._noon_arm_status(),
                "dispatch_gate": self._gate_status(),               # PS-197
                "companion": self._companion_status(),              # PS-15
                "tpoint_preflight": self._tpoint_pf_status(),       # 2026-10-16
                "focuser_shared": self._focuser_shared_status()}    # PS-326

    def _manual_disarm_status(self) -> dict | None:
        """Tonight's persisted manual disarm (blocks every auto-arm), or None."""
        try:
            from photonscript.scheduler import arm_memory
            return arm_memory.manual_disarm_tonight(self.config)
        except Exception:  # noqa: BLE001 (status is never fatal)
            return None

    def _gate_status(self) -> dict | None:
        """PS-197: the last dispatch gate verdict for the Arm card (this
        night only)."""
        g = getattr(self, "last_gate", None)
        if not isinstance(g, dict) or g.get("night") != self.plan.get("night_of"):
            return None
        return {k: g.get(k) for k in ("ok", "level", "action", "line", "at",
                                      "guided", "mode", "errors")}

    def _companion_status(self) -> dict | None:
        """PS-15: the last Piggy-600 companion dispatch for the Arm card
        (this night only)."""
        c = getattr(self, "companion", None)
        if not isinstance(c, dict) or c.get("night") != self.plan.get("night_of"):
            return None
        return {k: c.get(k) for k in ("state", "at", "detail", "sequence",
                                      "reason")}

    @staticmethod
    def _companion_redispatch_text(rec) -> str:
        """PS-15: the resume / restart message part for the companion
        re-dispatch outcome (a record from _dispatch_piggyback_companion)."""
        if not isinstance(rec, dict) or rec.get("state") in (None, "dispatched"):
            return "Piggy-600 companion re-dispatched"
        return (f"Piggy-600 companion NOT re-dispatched ({rec.get('state')}: "
                f"{str(rec.get('detail') or '')[:160]})")

    def _nina2_mount_status(self) -> dict | None:
        """PS-139: tonight's NINA #2 mount-instruction finding (chip)."""
        try:
            from photonscript.scheduler.nina2_mount_check import tonight
            return tonight(self.config)
        except Exception:  # noqa: BLE001 (cosmetic, never fatal)
            return None

    def _start_nina2_mount_check(self, reason: str) -> None:
        """PS-139: read-only check of NINA #2's loaded sequence for mount
        instructions, in the background (never blocks the arm / watch)."""
        try:
            from photonscript.scheduler.nina2_mount_check import check, enabled
            if enabled(self.config):
                self._nina2_task = asyncio.create_task(check(self.config, reason))
        except Exception as e:  # noqa: BLE001
            logger.warning("NINA #2 mount check not started: %s", e)

    def _shutdown_due_iso(self) -> str | None:
        """Planned dawn-shutdown time for the dashboard (None when unarmed)."""
        if self.state not in LIVE_STATES or not self.plan.get("dawn_utc"):
            return None
        try:
            return self._shutdown_due_at().isoformat() + "Z"
        except Exception:  # noqa: BLE001 (cosmetic, never fatal)
            return None

    def _noon_arm_status(self) -> dict:
        """Next noon auto re-arm, surfaced for the dashboard countdown chip."""
        enabled = bool(getattr(self.config, "noon_arm_enabled", False))
        out = {"enabled": enabled,
               "guiding": ("guided" if getattr(self.config, "noon_arm_guided",
                                                True) else "unguided")}
        if not enabled:
            return out
        try:
            from photonscript.shared.localtime import utc_offset_hours
            now = datetime.utcnow()
            off = utc_offset_hours(self.config, now)
            local = now + timedelta(hours=off)
            noon = local.replace(hour=12, minute=0, second=0, microsecond=0)
            if local >= noon:
                noon += timedelta(days=1)
            out["at_utc"] = (noon - timedelta(hours=off)).isoformat() + "Z"
        except Exception:  # noqa: BLE001 — chip is cosmetic, never fatal
            pass
        return out

    def _use_guiding(self, trial: bool = True) -> bool:
        """Resolve this night's guiding mode. An explicit arm-time choice
        ('guided' / 'unguided', alias 'encoders') wins; otherwise a guided
        trial night (guided_trial_night, trial=True), else the config
        default."""
        override = norm_guiding_mode(getattr(self, "guiding_override", None))
        if override == "guided":
            return True
        if override == "unguided":
            return False
        # 2026-10-26: a guided trial night (guided_trial_night) is guided
        # when nothing explicit chose
        if trial:
            try:
                from photonscript.scheduler.guided_commission import trial_tonight
                plan = getattr(self, "plan", None)
                if trial_tonight(self.config, plan.get("night_of")
                                 if isinstance(plan, dict) else None):
                    return True
            except Exception:  # noqa: BLE001
                pass
        return bool(self.config.guided_default)

    async def arm(self, guiding: str | None = None,
                  recipe: dict | None = None,
                  tpoint_override: bool = False,
                  armed_by: str = "manual") -> dict:
        """guiding: 'guided' (PHD2) or 'unguided' (Paramount MX on TPoint +
        ProTrack; 'encoders' is the old name and still accepted). None or an
        unknown value => use config.guided_default. A guided arm also
        runs the PS-89 PHD2 settings audit in the background (never blocks
        the arm; one push only on a FAIL). recipe (PS-181): a validated
        sideload.arm_recipe() dict run at pre-config for this night only;
        None = the normal night (an arm without one clears the last).
        tpoint_override (2026-10-16): the TPoint preflight's empty-model
        block is not enforced this night (the model was loaded by hand and
        TheSky has not rewritten TPoint's files).
        armed_by (2026-10-16): "manual" (the API / dashboard, the default) |
        "auto-evening" | "auto-noon". A manual arm clears tonight's persisted
        manual disarm and records its guiding mode for later auto-arms."""
        from photonscript.scheduler import arm_memory
        from photonscript.scheduler.night_plan import build_night_plan
        if self.state == WATCH_STATE:
            # PS-136: arming would stop the watched sideload at pre-config
            # and load PhotonScript's own night over it. Stop watching first.
            return {**self.status(), "refused": (
                "armer is WATCHING a sideloaded night: stop watching first "
                "(arming would replace the sequence NINA is running)")}
        self.guiding_override = norm_guiding_mode(guiding)
        self.armed_by = armed_by or "manual"
        self.armed_at = _iso(datetime.utcnow())
        if self.armed_by == "manual":
            arm_memory.clear_manual_disarm(self.config)
            # a guided trial night is one night: never remembered as the
            # manual mode later auto-arms inherit
            arm_memory.record_manual_arm(
                self.config, "guided" if self._use_guiding(trial=False) else "unguided")
        self._guiding_alerted = False  # fresh night — re-arm the guiding watchdog
        self._guiding_gate = GuidingAlertGate(self.config)  # fresh flap history
        self.shutdown = None  # a fresh arm starts a new night — clear the chip
        self._cancel_pause_wait()   # PS-64
        self.pause_info = None
        self.plan = build_night_plan(self.config)
        if "error" not in self.plan:
            self.plan["goals_fp"] = goals_fingerprint()   # 2026-10-26
        if (getattr(self, "block_decisions", None) or {}).get("night") != self.plan.get("night_of"):
            self.block_decisions = {}   # PS-85: decisions belong to one night
        self.recipe = None   # PS-181: a recipe belongs to the arm that set it
        self._recipe_pending = self._recipe_alert = None
        if (self.armed_by == "manual"
                and bool(getattr(self.config, "focus_calibration_tonight", False))
                and self._focus_cal_tonight()):
            # PS-144 (2026-11-27): an operator who turns the calibration back
            # on and arms by hand wants a second one tonight. PS-152's
            # once-per-night guard still covers every automatic path
            # (re-dispatch, resume, restart, auto-arm): only a manual arm
            # clears tonight's record.
            logger.info("Manual arm with focus_calibration_tonight on: tonight's "
                        "calibration record (%s) cleared for a second run",
                        (self.focus_cal or {}).get("status"))
            self.focus_cal = None
        self.tpoint_override = bool(tpoint_override)   # 2026-10-16, this arm only
        self.tpoint_pf = None
        if "error" in self.plan:
            self._set_state("ERROR", self.plan["error"])
            return self.status()
        # PS-212: the arm's own checks below wait for the plan heads-up
        from photonscript.scheduler.night_story import open_plan_window
        open_plan_window(self.config, self.plan)
        mode = ("guided (PHD2)" if self._use_guiding()
                else "unguided (TPoint + ProTrack)")
        if not recipe:
            # 2026-11-20: a recipe queued for this night (POST /api/arm/queue)
            # rides on whichever arm comes first, the noon auto-arm included
            try:
                from photonscript.scheduler import recipe_queue
                recipe = recipe_queue.take(self.config, self.plan.get("night_of"))
                if recipe:
                    logger.info("Arm takes the queued recipe for %s: %s",
                                self.plan.get("night_of"), recipe["label"])
            except Exception as e:  # noqa: BLE001 - never fail an arm over it
                logger.warning("queued recipe not attached: %s", e)
                recipe = None
        if not recipe:
            # 2026-10-28: the guided trial night carries the guider
            # commissioning recipe (guider_commission_on_trial_night)
            try:
                from photonscript.scheduler.guider_night import auto_recipe
                recipe = auto_recipe(self.config, self.plan.get("night_of"),
                                     self._use_guiding())
            except Exception as e:  # noqa: BLE001 - never fail an arm over it
                logger.warning("guider commissioning recipe not attached: %s", e)
        if recipe:
            self.recipe = {"id": recipe["id"], "label": recipe["label"],
                           "opts": dict(recipe.get("opts") or {}),
                           "night": self.plan.get("night_of"),
                           "status": "armed"}
            mode += f", with {recipe['label']} first"
        self.last_raw = None; self._set_state("ARMED",
                        f"Pre-config at {self.plan['preconfig_utc']}, "
                        f"{len(self.plan['targets'])} targets, "
                        f"{self.plan['dark_hours']}h dark — {mode}")
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        # 2026-10-16: TPoint / ProTrack preflight (TPoint's files only). An
        # empty model on an unguided arm: the fix is pushed now and every
        # dispatch refuses to load NINA #1 until it is back.
        await self._tpoint_preflight_at_arm()
        # Connect everything now (esp. the safety monitor) so a dead/slow
        # device shows up at arm time — hours before dark — not silently at
        # runtime. Connect-only; the night loop still gates imaging on safety.
        conn = ""
        if getattr(self.config, "connect_all_on_arm", True):
            try:
                res = await self.connect_all_rigs()
                conn = " | safety: " + res.get("rc16", {}).get("safetymonitor", "?")
            except Exception as e:  # noqa: BLE001
                logger.warning("connect_all at arm failed: %s", e)
        await self._focuser_shared_at_arm()   # PS-326, after the connects
        # PS-66: which guider NINA has (Direct Guider vs PHD2), for the
        # unguided dither choice and a guided-arm sanity alert.
        await self._check_guider_at_arm()
        # 2026-10-13: an unguided night must not have PHD2 connected in
        # NINA #1 (the meridian flip / autofocus would start it)
        await self._unguided_guard("arm")
        # PS-139: does NINA #2 hold slew / center / park instructions while
        # the RC16 is about to image? Read only, in the background.
        self._start_nina2_mount_check("arm")
        # PS-89: audit PHD2's settings against the desired state now that the
        # equipment is connected. In the background: it never blocks the arm.
        if (self._use_guiding() and getattr(self.config, "phd2_audit_enabled", True)
                and uses_phd2(self.config)):   # PS-296
            self._audit_task = asyncio.create_task(self._phd2_audit_at_arm())
        # PS-104: read-only TheSky / TPoint audit (no push, report only)
        if getattr(self.config, "thesky_audit_enabled", True):
            self._thesky_task = asyncio.create_task(self._thesky_audit_at_arm())
        # Settings ledger: every program's settings now that the equipment
        # is connected (read only, background)
        self._ledger("arm")
        # Pre-imaging state: force the cooler + dew heater OFF now, so they stay
        # off from arm until the sequence turns them on cool_lead min before dark.
        # ONLY here in the fresh-arm path — never in connect_all/restore, which
        # also run mid-night, so a restart while imaging can't kill cooling.
        # 2026-11-03: not once the cool lead has begun. A re-arm at 19:25
        # (30 -> 255 TPoint points) warmed both cameras mid-sequence.
        if getattr(self.config, "cooler_off_until_precool", True):
            if self._in_cool_window(datetime.utcnow()):
                logger.info("arm inside the cooling window: coolers left on")
            else:
                try:
                    await self._cooler_dew_off_all()
                except Exception as e:  # noqa: BLE001
                    logger.warning("pre-imaging cooler/dew off at arm failed: %s", e)
        # PS-170: NINA #1 / #2 (and PHD2 when guided) running? One page.
        await self._apps_alert("At arm")
        await notify(self.config,
                     f"ARMED for {self.plan['night_of']} [{mode}]: "
                     f"{', '.join(self.plan['targets'][:4])} — "
                     f"{self.plan['dark_hours']}h dark window.{conn}",
                     title="PhotonScript armed", kind="info")
        return self.status()

    async def _apps_alert(self, phase: str) -> None:
        """PS-170: page once per night and phase when an app tonight needs
        (NINA #1, NINA #2 with the piggyback on, PHD2 when guided) does not
        answer on its port. Report only; never raises."""
        key = (self.plan.get("night_of"), phase)
        done = getattr(self, "_apps_alerted", None)
        if done is None:
            done = self._apps_alerted = set()
        if key in done or not getattr(self.config, "app_lifecycle_alert", True):
            return
        done.add(key)
        try:
            from photonscript.scheduler import app_lifecycle as al
            apps = await asyncio.to_thread(al.probe, self.config)
            msg = al.alert_text(self.config, apps, self._use_guiding(), phase,
                                self.plan.get("preconfig_utc"))
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-170 apps check failed: %s", e)
            return
        if msg:
            logger.warning("PS-170 %s", msg)
            await notify(self.config, msg, title="PhotonScript apps not running",
                         priority=1, kind="act")

    def _unguided_dither(self) -> bool:
        """PS-66: dither the unguided targets tonight? Only on an unguided
        night with config unguided_dither on and NINA's guider (read at arm)
        being Direct Guider. A guided night's unguided fallback never does."""
        return (not self._use_guiding()
                and bool(getattr(self.config, "unguided_dither", False))
                and is_direct_guider(getattr(self, "guider_name", None)))

    async def _check_guider_at_arm(self) -> None:
        """PS-66: read NINA's guider name. Unguided arm with unguided_dither
        on but no Direct Guider: dithers stay off, one note. Guided arm with
        Direct Guider connected: one priority-1 alert (PHD2 StartGuiding,
        the calibration slot and the self-test would all fail). Never raises."""
        detail = self.detail          # _nina overwrites it on a failure
        try:
            data = await self._nina("guider")
        except Exception:  # noqa: BLE001
            data = None
        self.detail = detail
        payload = (data or {}).get("Response", data or {}) if isinstance(data, dict) else {}
        if not isinstance(payload, dict):
            payload = {}
        name = (payload.get("Name") or payload.get("DisplayName")
                or payload.get("DeviceId") or None)
        self.guider_name = str(name) if name else None
        self._persist()
        direct = is_direct_guider(self.guider_name)
        if self._use_guiding():
            app = guider_label(self.config)
            if direct:
                await notify(self.config,
                             "Armed GUIDED but NINA's guider is Direct Guider: "
                             f"StartGuiding ({app}) will fail tonight. Switch "
                             f"NINA's guider back to {app}, or re-arm unguided.",
                             title="PhotonScript guider", priority=1, kind="act")
            elif guider_name_matches(self.config, self.guider_name) is False:
                # PS-296: guider_app says one program, NINA drives another
                await notify(self.config,
                             f"Armed GUIDED with guider_app {app}, but NINA's "
                             f"guider is {self.guider_name}. Switch NINA #1's "
                             f"guider to {app} (Options > Equipment > Guider) or "
                             "set guider_app to match (System page).",
                             title="PhotonScript guider", priority=1, kind="act")
        elif getattr(self.config, "unguided_dither", False) and not direct:
            await notify(self.config,
                         f"Unguided dithers are OFF tonight: NINA's guider is "
                         f"{self.guider_name or 'unknown'}, not Direct Guider "
                         f"(unguided_dither needs it).",
                         title="PhotonScript guider", kind="info")

    def _guider_unwanted(self) -> bool:
        """2026-10-13: tonight is an armed UNGUIDED night (not watching a
        sideload), the unguided guard is on and no Direct Guider dithers
        are asked for: NINA #1's guider stays disconnected."""
        if self.state not in LIVE_STATES or self.state == WATCH_STATE:
            return False
        if self._use_guiding() or getattr(self.config, "unguided_dither", False):
            return False
        from photonscript.scheduler.unguided_guard import policy
        return policy(self.config) != "off"

    async def _unguided_guard(self, phase: str) -> dict | None:
        """2026-10-13 unguided guard (scheduler/unguided_guard.py): on an
        unguided night, a PHD2 guider connected in NINA #1 or anything
        guiding is disconnected / stopped or paged, per
        unguided_guider_policy. Guider commands only; never raises."""
        try:
            if self._use_guiding() or self.state == WATCH_STATE:
                return None
            from photonscript.scheduler import unguided_guard as ug
            night = self.plan.get("night_of")
            st = getattr(self, "_ug_state", None)
            if not st or st.get("night") != night:
                st = self._ug_state = ug.new_state(night)
            return await ug.check(self.config, ug.GuardIO(self), st, phase=phase)
        except Exception as e:  # noqa: BLE001
            logger.warning("unguided guard (%s) failed: %s", phase, e)
            return None

    async def _phd2_audit_at_arm(self) -> None:
        """PS-89 settings audit at arm. Never raises."""
        try:
            from photonscript.scheduler import phd2_audit
            a = await asyncio.wait_for(phd2_audit.at_arm(self.config), 180)
            logger.info("PHD2 settings audit at arm: %s", a.get("counts"))
        except Exception as e:  # noqa: BLE001
            logger.warning("PHD2 settings audit at arm failed: %s", e)

    async def _thesky_audit_at_arm(self) -> None:
        """PS-104 TheSky / TPoint audit at arm (read only; the audit itself
        never pushes). PS-138: on an unguided arm, one ProTrack warning when
        the audit does not read it on. Never raises."""
        try:
            from photonscript.scheduler import thesky_audit
            a = await asyncio.wait_for(
                thesky_audit.at_arm(self.config, armer_state=str(self.state or "")), 180)
            logger.info("TheSky audit at arm: %s", (a or {}).get("counts"))
            if a and not self._use_guiding():
                await self._warn_protrack_unguided(a)
        except Exception as e:  # noqa: BLE001
            logger.warning("TheSky audit at arm failed: %s", e)

    async def _warn_protrack_unguided(self, audit: dict) -> None:
        """PS-138: an unguided night depends on ProTrack. One push when the
        arm-time TheSky audit reads it off (unticked, or greyed because
        TheSky's mount is not connected / tracking) or cannot confirm it.
        A warning only: the arm goes ahead. Never raises."""
        try:
            from photonscript.scheduler.thesky_audit import protrack_status
            p = protrack_status(audit)
            self.protrack_state = p["state"]   # PS-212: the plan heads-up
            if p["state"] == "on":
                return
            if str(p.get("current") or "").startswith("not judged"):
                # PS-255: parked / not connected / not tracking at arm: the
                # boxes are greyed and unreadable. protrack_recheck judges
                # them once the mount tracks and pushes only if really off.
                logger.info("ProTrack at arm: %s (judged once tracking)", p.get("current"))
                return
            head = ("ProTrack is OFF" if p["state"] == "off"
                    else "ProTrack could not be confirmed on")
            await notify(self.config,
                         f"Armed UNGUIDED but {head} in TheSky "
                         f"({p.get('current') or 'not readable'}): unguided subs "
                         f"trail without it. {p['fix']}",
                         title="PhotonScript ProTrack", kind="act")
        except Exception as e:  # noqa: BLE001
            logger.warning("ProTrack check at arm failed: %s", e)

    async def disarm(self, manual: bool = False) -> dict:
        """manual (2026-10-16): an operator disarm (POST /api/arm
        armed=false). Persisted for tonight's night key, so no auto-arm
        (evening window or noon re-arm) re-arms this night, even after a
        restart. A manual Arm clears it."""
        prev = self.state
        if manual:
            from photonscript.scheduler import arm_memory
            arm_memory.record_manual_disarm(self.config)
        if prev == WATCH_STATE:
            # PS-136: stop watching only. The sideloaded sequence is NINA's
            # and keeps running; no make-safe. Never auto-adopt it again.
            self._watch_declined = str(((self.watch or {}).get("sideload")
                                        or {}).get("t") or "") or None
            self._watch_event("stop", "stopped watching by hand")
        self._cancel_pause_wait()   # PS-64
        self.pause_info = None
        self.recipe = None          # PS-181: the recipe was for this arm only
        self._recipe_pending = self._recipe_alert = None
        self._set_state("DISARMED", "")
        if self._task and not self._task.done():
            self._task.cancel()
        if prev == WATCH_STATE:
            await notify(self.config, "Stopped watching the sideloaded night. "
                         "NINA keeps running it; no dawn check, guiding "
                         "watchdog or update refusal from the armer now.",
                         title="PhotonScript watching", kind="info")
        if prev in ("RUNNING", "PAUSED_UNSAFE", PAUSE_STATE):
            report = await self.make_safe()
            await notify(self.config, f"Disarmed — {report}",
                         title="PhotonScript disarmed", priority=1, kind="info")
        return self.status()

    async def make_safe(self) -> str:
        """Stop the sequence, stop the guider, warm the camera, park the mount.

        Works from any state: if a device is disconnected, connect it and
        retry; if it stays disconnected that is benign (nothing to make
        safe), reported as 'skipped' rather than FAILED.
        """
        steps = []
        ok = await self._nina("sequence_stop") is not None
        steps.append(f"stop:{'ok' if ok else 'FAILED'}")
        # PS-91: stop PHD2 before parking (NINA's End-area StopGuiding never
        # runs once the sequence is stopped). Never blocks the park.
        steps.append(f"guider stop:{await self._stop_guider_best_effort()}")
        # Make-safe is an abort: warm instantly (minutes=0 by default) so cutting
        # the TEC isn't held up by a ramp. gradual_warm_minutes can restore one.
        warm_min = float(getattr(self.config, "gradual_warm_minutes", 0.0))
        step_params = {"camera_warm": {"minutes": warm_min}}
        for label, key, connect_key in (
                ("warm", "camera_warm", "camera_connect"),
                ("park", "mount_park", "mount_connect")):
            kw = step_params.get(key, {})
            if key == "mount_park":
                # PS-159: NINA says already parked = ok. Make-safe is an
                # abort, so a disconnected mount still gets connect + park
                # below rather than trusting TheSky / the mount log.
                parked, src = await self._park_state()
                if parked and src == "NINA":
                    steps.append("park:ok (already parked)")
                    continue
            ok = await self._nina(key, **kw) is not None
            if not ok and "not connected" in (self.detail or "").lower():
                # Try connecting the device, then retry once
                if await self._nina(connect_key) is not None:
                    ok = await self._nina(key, **kw) is not None
                if not ok and "not connected" in (self.detail or "").lower():
                    steps.append(f"{label}:skipped (not connected)")
                    continue
            steps.append(f"{label}:{'ok' if ok else f'FAILED ({self.detail})'}")
        self.last_raw = None
        report = "make-safe " + " | ".join(steps)
        logger.warning(report)
        if "park:ok" in report:
            self._park_stick_later("make-safe")   # PS-238
        return report

    async def connect_all(self, rig: str = "rc16") -> dict:
        """Actively connect every device a rig owns — for RC16 that's camera,
        filter wheel, focuser, mount, guider, weather, and ESPECIALLY the safety
        monitor; for the piggyback just its camera + focuser. Reuses preflight's
        connect-with-retry against the rig's NINA instance.

        Connect-only: nothing slews, cools, or opens the roof, and the night
        loop's SafetyMonitorCondition still gates all imaging. This just makes
        equipment (e.g. the AARO Alpaca safety monitor that intermittently times
        out) come up on arm/restart.
        """
        from photonscript.scheduler.preflight import _ensure_connected
        from photonscript.shared.rigs import rig_config, rig_connect_devices
        cfg = rig_config(self.config, rig)
        results = {}
        # PS-238: the mount last, so its connect guard (no connect while
        # TheSky reads it parked or the roof reads unsafe and no night runs;
        # preflight._ensure_connected -> unpark_guard) sees a connected
        # safety monitor. A skip is "skipped (mount parked by day)" /
        # "skipped (roof unsafe)" (info on the PS-255 pre-arm page).
        devices = sorted(rig_connect_devices(self.config, rig),   # PS-189: + flat device
                         key=lambda d: d == "mount")
        for dev in devices:
            if dev == "guider" and self._guider_unwanted():
                # 2026-10-13: an unguided night leaves NINA's guider
                # disconnected (the meridian flip would start PHD2)
                results[dev] = "skipped (unguided night)"
                continue
            try:
                connected, _payload, err = await _ensure_connected(
                    cfg, dev, attempts=2)
                results[dev] = "connected" if connected else (err or "not connected")
            except Exception as e:  # noqa: BLE001
                results[dev] = f"{type(e).__name__}: {e}"
        logger.info("connect_all (%s): %s", rig, results)
        return results

    async def connect_all_rigs(self) -> dict:
        """Connect every enabled rig (main + piggyback). Returns {rig: {...}}."""
        from photonscript.shared.rigs import rig_ids
        out = {}
        for rig in rig_ids(self.config):
            out[rig] = await self.connect_all(rig)
        return out

    def _in_cool_window(self, now: datetime) -> bool:
        """True from cool_lead min before astro dusk to astro dawn: the
        sequence may be cooling, so an arm must not force the coolers off.
        No dusk / dawn in the plan = False (the old behaviour)."""
        try:
            dusk = datetime.fromisoformat(self.plan["dusk_utc"].rstrip("Z"))
            dawn = datetime.fromisoformat(self.plan["dawn_utc"].rstrip("Z"))
        except Exception:  # noqa: BLE001
            return False
        lead = timedelta(minutes=int(getattr(self.config, "cool_lead_minutes", 30)))
        return dusk - lead <= now < dawn

    async def _cooler_dew_off_all(self) -> None:
        """Force the cooler (warm) + dew heater OFF on every enabled rig. Called
        at fresh arm so both stay off until the night sequence turns them on
        cool_lead min before astro dark. Best-effort per rig; never raises."""
        await self.cooler_dew_off()

    async def cooler_dew_off(self, skip_rigs: dict | None = None) -> dict:
        """PS-131: the cooler-off step on its own (no arm), so the noon re-arm
        can force the coolers off even when the PS-125 guard skips the arm.
        skip_rigs {rig: why} leaves those rigs alone. Best-effort per rig,
        never raises; returns {rig: short result text}."""
        from photonscript.shared.rigs import (rig_ids, rig_config, nina_warm,
                                              nina_dew_heater)
        warm_min = float(getattr(self.config, "gradual_warm_minutes", 0.0))
        out: dict = {}
        for rig in rig_ids(self.config):
            if skip_rigs and rig in skip_rigs:
                out[rig] = f"left alone ({skip_rigs[rig]})"
                continue
            rc = rig_config(self.config, rig)
            try:
                w = await nina_warm(rc.nina_base_url, minutes=warm_min)
                d = await nina_dew_heater(rc.nina_base_url, False)
                out[rig] = (f"cooler {'off' if w.get('ok') else 'FAILED'}, "
                            f"dew {'off' if d.get('ok') else 'FAILED'}")
            except Exception as e:  # noqa: BLE001
                logger.warning("cooler/dew off (%s) failed: %s", rig, e)
                out[rig] = f"FAILED ({type(e).__name__})"
        return out

    async def _stop_guider_best_effort(self) -> str:
        """PS-91: ask NINA to stop the guider. Returns 'ok', 'ok (<why>)'
        when there was nothing to stop (PS-159), or 'FAILED'. Never raises:
        every shutdown path must still reach the park."""
        idle = await self._guider_idle()
        if idle:
            return f"ok ({idle})"
        try:
            if await self._nina("guider_stop") is not None:
                return "ok"
        except Exception as e:  # noqa: BLE001
            logger.warning("guider stop failed: %s", e)
        # PS-159: the stop can fail because the guider went away meanwhile
        # (NINA's End-area DisconnectAllEquipment): nothing left to stop.
        idle = await self._guider_idle()
        return f"ok ({idle})" if idle else "FAILED"

    async def _guider_idle(self) -> str | None:
        """PS-159: why there is no guiding to stop ("not connected" /
        "stopped"), or None when PHD2 may be guiding or NINA cannot be
        read (then the stop is tried and a failure stays a failure)."""
        try:
            data = await self._nina("guider")
        except Exception:  # noqa: BLE001
            return None
        g = data.get("Response", data) if isinstance(data, dict) else None
        if not isinstance(g, dict):
            return None
        if g.get("Connected") is False:
            return "not connected"
        state = str(g.get("State") or "").strip().lower()
        if g.get("Connected") is True and state in ("stopped", "idle"):
            return "stopped"
        return None

    async def _park_state(self) -> tuple[bool | None, str]:
        """PS-159: (parked, source) read before the park, so a mount the
        sequence's own End area already parked (and DisconnectAllEquipment
        then disconnected) is "already parked", not a failed park.

        NINA's mount info first. Only when NINA has the mount disconnected
        or cannot be reached: TheSky's own view over TCP 3040 (read-only,
        never Connect(): the TheSky safety semantics stay with TheSky), then
        the last line of the PS-67 mount log (last known state). parked is
        None when nothing can say."""
        try:
            data = await self._nina("mount_info")
        except Exception:  # noqa: BLE001
            data = None
        m = data.get("Response", data) if isinstance(data, dict) else None
        if isinstance(m, dict) and m.get("Connected") is not False:
            if "AtPark" in m:
                return bool(m.get("AtPark")), "NINA"
            return None, ""
        ts = await self._thesky_parked()
        if ts is not None:
            return ts, "TheSky"
        ml = self._mount_log_parked()
        if ml is not None:
            return ml, "mount log"
        return None, ""

    async def _thesky_parked(self) -> bool | None:
        """TheSky's IsParked when its mount is connected (read-only
        mount_flags script), else None. Never raises."""
        def _read():
            from photonscript.telescope_agent.thesky_client import TheSkyClient
            cl = TheSkyClient(getattr(self.config, "thesky_tcp_host", "localhost"),
                              int(getattr(self.config, "thesky_tcp_port", 3040)
                                  or 3040), timeout=5.0)
            return cl.mount_flags()
        try:
            mf = await asyncio.wait_for(asyncio.to_thread(_read), timeout=8.0)
        except Exception as e:  # noqa: BLE001
            logger.info("TheSky park read unavailable: %s", e)
            return None
        from photonscript.telescope_agent.thesky_client import _truthy
        if not isinstance(mf, dict) or not _truthy(mf.get("connected")):
            return None
        if mf.get("parked") in (None, ""):
            return None
        return _truthy(mf.get("parked"))

    def _mount_log_parked(self) -> bool | None:
        """The parked flag of the newest real mount-log line (tonight's
        file, else the previous night's), or None when there is no log.
        Offline markers are skipped: the last known state is the line
        before the outage."""
        try:
            from photonscript.shared import mount_log
            from photonscript.shared.phd2_store import night_of
            now = datetime.utcnow()
            for when in (now, now - timedelta(days=1)):
                lines = mount_log.load(self.config, night_of(self.config, when))
                real = [r for r in lines if not mount_log.is_offline(r)]
                if real:
                    return bool(real[-1].get("parked"))
        except Exception as e:  # noqa: BLE001
            logger.info("mount log park read failed: %s", e)
        return None

    _park_verify_s = 120.0
    _park_verify_poll_s = 5.0

    async def _park_verified(self) -> tuple[bool | None, str]:
        """PS-253: (parked, source) after a park command, polled until the
        mount reports parked or _park_verify_s passes. TheSky's own IsParked
        wins over NINA's AtPark (NINA reported parked on 2026-11-12 after its
        ASCOM Park threw); NINA, then the mount log, only when TheSky cannot
        say. Never raises."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(self._park_verify_s))
        last: tuple[bool | None, str] = (None, "")
        while True:
            try:
                ts = await self._thesky_parked()
                last = (ts, "TheSky") if ts is not None else await self._park_state()
            except Exception as e:  # noqa: BLE001
                logger.info("park verify read failed: %s", e)
            if last[0]:
                return last
            if loop.time() >= deadline:
                return last
            await asyncio.sleep(max(0.5, float(self._park_verify_poll_s)))

    async def _park_step(self) -> str:
        """PS-159: the dawn shutdown's park, reading the state first.
        Already parked = "park ok (already parked[, source])"; a failed
        park that turns out parked on a re-read is ok too. Only a park
        that failed on a mount not known to be parked is FAILED."""
        parked, src = await self._park_state()
        if parked:
            return "park ok (already parked" + (
                f", {src}" if src and src != "NINA" else "") + ")"
        try:
            ok = await self._nina("mount_park") is not None
        except Exception as e:  # noqa: BLE001
            self.detail = f"mount_park: {e}"
            ok = False
        if ok:
            # PS-253: a reply is not a park. 2026-11-12 05:52 NINA's ASCOM
            # Park threw (NullReferenceException), NINA still logged "Mount
            # has parked", the API answered, and this step said "park ok"
            # while the mount kept tracking west with the roof open.
            parked, src = await self._park_verified()
            if parked:
                return "park ok"
            if parked is False:
                return (f"park FAILED (commanded, but {src} still reports the "
                        f"mount unparked after {self._park_verify_s:g} s)")
            return "park ok (unverified: neither TheSky nor NINA reads the mount)"
        why = self.detail
        parked, src = await self._park_state()
        if parked:
            return f"park ok (already parked, {src})"
        return f"park FAILED ({why})"

    # -- PS-238: park sticks -------------------------------------------------
    # The Bisque driver's UnparkOnConnect unparks the mount whenever something
    # connects it (2026-11-02: NINA #1's mount auto-reconnect undid parks
    # within 5 s). After every PhotonScript park the state is read again
    # _park_stick_s later; unparked = NINA #1 lets go of the mount, the
    # existing park path parks again (PS-253 verify), one P1 push. One
    # recovery per park: a second unpark is pushed, not fought.
    _park_stick_s = 30.0

    async def _stick_parked(self) -> tuple[bool | None, str]:
        """(parked, source): TheSky's IsParked first (read only), else
        _park_state's NINA / mount-log reads. Never raises."""
        try:
            ts = await self._thesky_parked()
            if ts is not None:
                return ts, "TheSky"
            return await self._park_state()
        except Exception as e:  # noqa: BLE001
            logger.info("park stick read failed: %s", e)
            return None, ""

    def _park_stick_later(self, why: str) -> None:
        """Schedule the re-read after a park (no-op when _park_stick_s <= 0,
        outside a running loop, or while one is already pending)."""
        try:
            if float(self._park_stick_s) <= 0:
                return
            t = self._park_stick_task
            if t is not None and not t.done():
                return
            self._park_stick_task = asyncio.create_task(
                self._park_stick_check(why, str(self.state or "")))
        except RuntimeError:
            pass
        except Exception as e:  # noqa: BLE001
            logger.warning("park stick not scheduled: %s", e)

    async def _park_stick_check(self, why: str, state0: str,
                                delay_s: float | None = None, notify_fn=None) -> dict:
        """PS-238: is the mount still parked delay_s after the `why` park?
        Skipped when the armer moved on (state changed, a dispatch in
        flight) or NINA #1 runs a sequence (its own unpark). Never raises."""
        from photonscript.scheduler import unpark_guard as ug
        delay = float(self._park_stick_s if delay_s is None else delay_s)
        res: dict = {"why": why, "at": None, "result": None}
        try:
            await _armer_sleep(max(0.0, delay))
            res["at"] = datetime.utcnow().replace(microsecond=0).isoformat() + "Z"
            if str(self.state or "") != state0 or self.dispatch_in_flight():
                res["result"] = "skip (the armer moved on)"
                return res
            from photonscript.scheduler.dawn_mount_check import nina_busy
            busy = await nina_busy(self.config)
            if busy:
                res["result"] = f"skip (NINA #1 runs {busy[-1]})"
                return res
            parked, src = await self._stick_parked()
            res["parked"], res["source"] = parked, src
            if parked is not False:
                res["result"] = "held" if parked else "unknown (nothing reads the mount)"
                return res
            disc = await self._nina("mount_disconnect") is not None
            conn = await self._nina("mount_connect") is not None
            step = await self._park_step()
            await _armer_sleep(max(0.0, delay))
            again, src2 = await self._stick_parked()
            after = ("it held" if again else
                     f"it is UNPARKED AGAIN ({src2})" if again is False else
                     "nothing reads the mount")
            res.update(result="re-parked", step=step, held=again is True,
                       disconnect=disc, connect=conn)
            msg = (f"Park undone: after the {why} park, {src} read the mount "
                   f"UNPARKED {delay:g} s later (the Bisque driver's Unpark on "
                   "connect: something reconnected the mount). PhotonScript "
                   f"disconnected NINA #1's mount ({'ok' if disc else 'FAILED'}), "
                   f"reconnected it ({'ok' if conn else 'FAILED'}) and parked "
                   f"again: {step}; {delay:g} s later {after}. For good: "
                   f"{ug.FIX_UNPARK}. If it unparks again: NINA #1 > Equipment > "
                   "Mount > Disconnect, then TheSky: Telescope > Park.")
            res["msg"] = msg
            logger.warning("PS-238 %s", msg)
            try:
                await (notify_fn or notify)(
                    self.config, msg, title="PhotonScript park undone",
                    priority=1, kind="act", safety=True)
            except Exception as e:  # noqa: BLE001
                logger.warning("park undone push failed: %s", e)
            return res
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("park stick check failed: %s", e)
            res["result"] = f"error ({e})"
            return res
        finally:
            self.park_stick = res

    async def _close_piggy_cover(self) -> str | None:
        """PS-189: panel light off + cover closed on NINA #2 when the
        Piggy-600 has its Wanderer Cover (dawn shutdown, unsafe stop,
        paused unsafe park). The step text, or None when there is no cover.
        Never raises."""
        from photonscript.shared.rigs import (PIGGYBACK, cover_enabled, rig_config,
                                              rig_ids, nina_cover_close)
        if PIGGYBACK not in rig_ids(self.config) or not cover_enabled(self.config):
            return None
        try:
            res = await nina_cover_close(rig_config(self.config, PIGGYBACK).nina_base_url)
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "detail": str(e)}
        if not res.get("ok"):
            logger.warning("piggyback cover close failed: %s", res.get("detail"))
        return f"piggyback cover close {'ok' if res.get('ok') else 'FAILED'}"

    # -- dawn shutdown -----------------------------------------------------------

    async def dawn_shutdown(self, reason: str = "dawn") -> str:
        """Positive end-of-night shutdown — never assume NINA's End area ran.

        An all-night-unsafe night leaves the sequence wedged inside
        WaitUntilSafe until the NEXT evening's dispatch replaces it, so the
        End area (dew off + warm) runs ~24 h late and both coolers hold
        setpoint all day (seen 2026-09-15). This stops the sequence and the
        guider, warms + dew-offs EVERY rig, parks the mount, then verifies cooler state once
        the warm ramp is done and alerts if anything is still cooling.
        """
        from photonscript.shared.rigs import (rig_ids, rig_config, nina_warm,
                                              nina_dew_heater, nina_sequence_stop,
                                              RC16)
        steps = []
        ok = await self._nina("sequence_stop") is not None
        steps.append(f"stop {'ok' if ok else 'FAILED'}")
        # PS-91: stopping the sequence skips its End-area StopGuiding, so PHD2
        # kept "guiding" a parked scope after the roof closed (2026-09-26
        # session 21). Stop it here, before the park; a failure never blocks.
        steps.append(f"guider stop {await self._stop_guider_best_effort()}")
        warm_min = float(getattr(self.config, "gradual_warm_minutes", 0.0))
        for rig in rig_ids(self.config):
            rc = rig_config(self.config, rig)
            if rig != RC16:
                # PS-36: also stop the other rig's sequence (the NINA #2
                # companion). By now its dawn flats are done or impossible; a
                # companion left waiting for safe could otherwise resume
                # lights/flats after sunrise if the roof reopens.
                st = await nina_sequence_stop(rc.nina_base_url)
                steps.append(f"{rig} stop {'ok' if st.get('ok') else 'FAILED'}")
                # PS-189: the Wanderer Cover stays closed by day
                cov = await self._close_piggy_cover()
                if cov:
                    steps.append(cov)
            w = await nina_warm(rc.nina_base_url, minutes=warm_min)
            d = await nina_dew_heater(rc.nina_base_url, False)
            steps.append(f"{rig} warm {'ok' if w.get('ok') else 'FAILED'}"
                         f"/dew {'ok' if d.get('ok') else 'FAILED'}")
        steps.append(await self._park_step())
        if steps[-1].startswith("park ok"):
            self._park_stick_later("dawn shutdown")   # PS-238
        self.shutdown = {"at": datetime.utcnow().isoformat() + "Z",
                         "reason": reason, "steps": steps, "verify": None,
                         # PS-159: real failures only (already parked /
                         # guider not running are ok); _notify_complete
                         # pages on these
                         "failed": [s for s in steps if "FAILED" in s]}
        self.recipe = None   # PS-181: the night is over; the recipe was its
        self._persist()
        try:   # deep night: the tonight-only mode override was this night's
            from photonscript.scheduler.deep_night import clear_at_dawn
            dn_txt = clear_at_dawn(self.config, (self.plan or {}).get("night_of"))
            if dn_txt:
                steps.append(dn_txt)
        except Exception as e:  # noqa: BLE001
            logger.warning("night mode dawn clear failed: %s", e)
        try:   # night pilot: tonight-only goal changes (sub caps, skips) undone
            from photonscript.scheduler.night_pilot import dawn_revert
            np_txt = dawn_revert(self.config, (self.plan or {}).get("night_of"))
            if np_txt:
                steps.append(np_txt)
        except Exception as e:  # noqa: BLE001
            logger.warning("night pilot dawn revert failed: %s", e)
        try:   # goals paused for tonight only (PATCH paused_tonight) back
            from photonscript.scheduler.tonight_pause import dawn_restore
            tp_txt = dawn_restore(self.config, (self.plan or {}).get("night_of"))
            if tp_txt:
                steps.append(tp_txt)
        except Exception as e:  # noqa: BLE001
            logger.warning("tonight pause dawn restore failed: %s", e)
        # Verify + alert once NINA's warm has had time to finish (PS-77: the
        # 5 min check fired mid-warm on 2026-09-27, see _shutdown_verify_delay_s).
        asyncio.create_task(self._verify_shutdown(
            delay_s=self._shutdown_verify_delay_s()))
        # Grade + thumbnail the night now (background threads), so the Runs
        # page opens instantly in the morning instead of starting the work on
        # first view. Best-effort: never blocks or fails the shutdown.
        try:
            from photonscript.scheduler.runs import post_night_warm
            nights = post_night_warm(self.config)
            if nights:
                steps.append("prewarm " + ",".join(nights))
        except Exception as e:  # noqa: BLE001
            logger.warning("post-night grade/thumbnail warm failed: %s", e)
        report = " | ".join(steps)   # ASCII: it goes into pushes
        logger.warning("dawn shutdown (%s): %s", reason, report)
        return report

    async def _notify_complete(self, msg: str, reason: str | None = None) -> None:
        """The dawn "Night complete" push. PS-27: adds the Piggy-600 split
        rate when the Piggy took lights; over piggyback_split_alert_pct the
        push goes out at priority 1 with a short hint.

        PS-166 (2026-10-12): every line carries a priority and fit_push
        keeps the push inside Pushover's 1024 characters: card details go
        first, then the calibration / integration notes, then the per-rig
        lines; the headline and a shutdown failure stay. A trimmed push
        ends with the dashboard link (the Morning report card)."""
        from photonscript.scheduler import morning_report as mr
        from photonscript.scheduler.split_guard import morning_split_note
        parts = [(mr.PRI_KEEP, ln) for ln in str(msg).splitlines()]

        def add(pri, text):
            parts.extend((pri, ln) for ln in str(text or "").splitlines() if ln)
        line, alert = morning_split_note(self.config, self.plan.get("night_of"))
        add(mr.PRI_RIG, line)
        try:  # PS-142: ledgers the desktop integrator posted in the last 24 h
            from photonscript.scheduler.integrations import morning_note
            add(mr.PRI_NOTE, morning_note(self.config))
        except Exception as e:  # noqa: BLE001 - the dawn push always goes out
            logger.debug("integration morning note unavailable: %s", e)
        try:  # PS-160: what calibration the lights still owe
            from photonscript.scheduler.calibration_owed import (
                morning_note as cal_note)
            add(mr.PRI_NOTE, await asyncio.wait_for(
                asyncio.to_thread(cal_note, self.config), timeout=60))
        except Exception as e:  # noqa: BLE001 - the dawn push always goes out
            logger.debug("calibration morning note unavailable: %s", e)
        try:  # PS-166: the morning report card, per rig
            card = await asyncio.wait_for(asyncio.to_thread(
                mr.push_text, self.config, self.plan.get("night_of")), timeout=60)
            parts.extend(mr.card_parts(card))
        except Exception as e:  # noqa: BLE001 - the dawn push always goes out
            logger.debug("morning report card unavailable: %s", e)
        failed =(self.shutdown or {}).get("failed") or []
        if failed:   # PS-159: a real shutdown failure pages
            parts.append((mr.PRI_KEEP, f"Shutdown step FAILED: {'; '.join(failed)}"))
        # PS-212: the shutdown summary goes to the storyline (info); the
        # push is the end-of-night report (one story, with the split note
        # and integration lines), and a failed shutdown step is a safety act
        await notify(self.config, mr.fit_push(parts), title="PhotonScript complete",
                     priority=1 if (alert or failed) else 0, kind="info")
        extra = [(1, line)] if line else []
        await self._end_of_night(reason or "dawn", extra=extra)

    def _shutdown_verify_delay_s(self) -> int:
        """When to check that every cooler really went off after a warm.

        NINA's WarmCamera (CameraVM) sets the setpoint to +20 C and keeps the
        TEC ON until the sensor reaches 19 C; if it cannot (ambient below
        ~19 C, the AARO dawn case) it gives up after a 2 min stall, or after
        its duration + 15 min timeout when the camera keeps reporting cooler
        power, then waits 20 s and turns the cooler off. A 5 min check lands
        mid-warm (2026-09-27 12:23Z: 17.9 C, cooler on) and its retry restarts
        NINA's clock. Wait out the whole window: warm minutes + 17 min."""
        warm_min = float(getattr(self.config, "gradual_warm_minutes", 0.0))
        return max(300, int((warm_min + 17.0) * 60))

    async def _verify_shutdown(self, delay_s: int = 300):
        """Post-shutdown check: is every cooler actually OFF? One retry, then a
        priority alert — a cooler at setpoint all day is exactly the failure
        dawn_shutdown exists to prevent, so the check is not optional."""
        from photonscript.shared.rigs import (rig_ids, rig_config, nina_warm,
                                              nina_dew_heater, nina_camera_info)
        await asyncio.sleep(delay_s)
        rigs: dict = {}
        still_on: list[str] = []
        for rig in rig_ids(self.config):
            rc = rig_config(self.config, rig)
            info = await nina_camera_info(rc.nina_base_url)
            if not info:
                rigs[rig] = "unreachable"
                continue
            on = bool(info.get("CoolerOn", False))
            rigs[rig] = {"cooler_on": on,
                         "temp_c": info.get("Temperature"),
                         "dew_on": info.get("DewHeaterOn")}
            if on:
                still_on.append(rig)
                await nina_warm(rc.nina_base_url,
                                minutes=float(getattr(
                                    self.config, "gradual_warm_minutes", 0.0))
                                )  # one retry
                await nina_dew_heater(rc.nina_base_url, False)
        ok = not still_on
        if self.shutdown is not None:
            self.shutdown["verify"] = {"at": datetime.utcnow().isoformat() + "Z",
                                       "ok": ok, "rigs": rigs}
            self._persist()
        if not ok:
            await notify(self.config,
                         "Dawn-shutdown check: cooler STILL ON on "
                         f"{', '.join(still_on)} — retried warm + dew-off once. "
                         "If it persists use Stop & Make Safe and check NINA.",
                         title="PhotonScript shutdown warning", priority=1, kind="act", safety=True)

    # -- ninaAPI helpers ---------------------------------------------------------

    async def _nina(self, key: str, method: str = "GET",
                    json_body=None, **params):
        base = self.config.nina_base_url.rstrip("/")
        for path in NINA_PATHS[key]:
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    if method == "POST":
                        r = await client.post(base + path, json=json_body,
                                              params=params or None)
                    else:
                        r = await client.get(base + path, params=params or None)
                    if r.status_code == 404:
                        continue  # try next candidate path
                    r.raise_for_status()
                    data = r.json()
                    if isinstance(data, dict) and data.get("Success") is False:
                        logger.error("ninaAPI %s: %s", key, data.get("Error"))
                        self.detail = f"{key}: {data.get('Error')}"
                        return None
                    return data
            except Exception as e:  # noqa: BLE001
                logger.error("ninaAPI %s (%s) failed: %s", key, path, e)
                self.detail = f"{key}: {e}"
                return None
        logger.error("ninaAPI %s: no endpoint candidate worked", key)
        return None

    async def _maybe_warn_not_guiding(self, now: datetime) -> None:
        """Guided-but-not-guiding watchdog with escalation + auto-recovery.

        Armed guided but PHD2 isn't actually locked-and-guiding well past the
        grace window? Escalate along a ladder instead of firing once and moving
        on (the 2026-09-24 silent failure was armed-guided/PHD2-idle → every
        900s sub trailed; the 2026-09-26 failure was PHD2 stuck recalibrating,
        "star did not move enough"):
          1. warn once (Pushover) — a hard idle/stopped trips on the first tick;
             a "working" state (calibrating/looping/settling) only after it
             persists (GUIDING_WORKING_WARN_TICKS), so a normal dither settle
             never false-fires;
          2. still unlocked after GUIDING_RECOVER_AFTER_TICKS → ONE automatic
             PHD2 guider restart (opt out with guiding_auto_recover=false) to
             break a stuck loop; the restart doesn't force calibration, so
             Auto-restore reuses a good calibration when one exists;
          3. still unlocked after GUIDING_ESCALATE_AFTER_TICKS → a priority
             escalation Pushover asking for hands-on intervention.
        Recovering to a locked 'Guiding' state resets the episode so the
        watchdog re-arms for a later failure the same night. Fails safe: NINA
        unreachable never alarms or acts.

        PS-66 (2026-09-26: PHD2 flapped LostLock/Guiding all night, 77 guiding
        pushes): pushes go through GuidingAlertGate. Lost / flapping /
        auto-recovery pushes share one budget of one per
        guiding_alert_repeat_min; a flap becomes one "guiding flapping: N
        losses" push; held events are audited; and
        "recovered" pushes only after a loss of guiding_recovered_push_min or
        more. Every held event is still audited (sent=false). The priority-2
        escalation (lost continuously for the whole ladder) still goes out, at
        most once per window.
        """
        if not self._use_guiding():
            return
        dusk = self.plan.get("dusk_utc")
        if not dusk:
            return
        try:
            dusk_dt = datetime.fromisoformat(dusk.rstrip("Z"))
        except Exception:  # noqa: BLE001
            return
        grace = int(getattr(self.config, "guiding_watchdog_grace_min", 20))
        # Give guiding time to start after dark (slew → center → AF → cal → settle).
        if now < dusk_dt + timedelta(minutes=grace):
            return
        data = await self._nina("guider")
        if data is None:
            return  # NINA unreachable — don't false-alarm or act
        payload = data.get("Response", data)
        connected = bool(payload.get("Connected", False))
        state = str(payload.get("State", "") or "") if connected else "disconnected"
        s = state.lower()
        # Locked-and-guiding is the only fully-healthy state. calibrating/looping/
        # settling are "working" — fine transiently (the grace covers real
        # startup), but past the grace, persistent working == a stuck cal loop.
        healthy = s in ("guiding", "settledone")
        working = s in ("calibrating", "looping", "settling")

        if healthy:
            if self._guiding_alerted:
                # PS-66: a short blip's "recovered" is audit-only (priority -1);
                # only a real outage earns a push.
                push, lost_min = self._guiding_gate.on_recovered(now)
                msg = ("Guiding recovered: PHD2 is locked and guiding again "
                       f"(lost for {lost_min:.0f} min).")
                if push:
                    await notify(self.config, msg, title="PhotonScript guiding", kind="info")
                else:
                    record(self.config, msg, title="PhotonScript guiding",
                           priority=-1, reason="guiding-short-loss")
            self._not_locked_ticks = 0
            self._not_locked_since = None
            self._guiding_alerted = False
            self._guiding_recovered = False
            self._guiding_escalated = False
            return

        # --- not locked: climb the escalation ladder --------------------------
        self._not_locked_ticks += 1
        ticks = self._not_locked_ticks
        if self._not_locked_since is None:
            self._not_locked_since = now
        mins = int((now - dusk_dt).total_seconds() // 60)
        what = (f"stuck in '{state}' — calibrating/looping but never locking "
                "(calibration likely failing, e.g. 'star did not move enough': "
                "check mount tracking, or recalibrate near Dec 0 at the meridian)"
                if working else
                f"not guiding (state: {state or 'unknown'})")

        # 1) First warning. Idle trips immediately; a working state must persist.
        warn_ready = (not working) or ticks >= GUIDING_WORKING_WARN_TICKS
        if warn_ready and not self._guiding_alerted:
            self._guiding_alerted = True
            lead = ("Watching a guided sideloaded target" if self.state == WATCH_STATE
                    else "Armed GUIDED")   # PS-136
            msg = (f"{lead} but PHD2 is {what}, {mins} min into "
                   "dark, subs are likely trailing.")
            # PS-66: first loss pushes; repeats inside the window are held
            # (audited) and a flap turns into one "flapping: N losses" push.
            action = self._guiding_gate.on_lost(now, self._not_locked_since)
            if action == "push":
                await notify(self.config, msg, title="PhotonScript guiding",
                             priority=1, kind="act", fact="guiding-lost")
            else:
                record(self.config, msg, title="PhotonScript guiding",
                       priority=1, reason="guiding-repeat-held")
                if action == "flap":
                    await notify(self.config,
                                 self._guiding_gate.flap_message(now),
                                 title="PhotonScript guiding", priority=1, kind="info")

        # 2) One automatic guider restart to break a stuck loop.
        if (self._guiding_alerted and ticks >= GUIDING_RECOVER_AFTER_TICKS
                and not self._guiding_recovered
                and getattr(self.config, "guiding_auto_recover", True)):
            self._guiding_recovered = True
            ok = await self._restart_guiding()
            if ok is None:
                # PS-154: held, the mount is parked / not tracking;
                # _restart_guiding re-armed the restart for a later tick.
                # Audited once per episode, never pushed (the NINA watch
                # "parked" / "stuck" alarm is the page for that).
                if not self._guider_hold_logged:
                    self._guider_hold_logged = True
                    record(self.config, "Auto-recovery held: not starting "
                           f"PHD2 guiding ({self.detail}).",
                           title="PhotonScript guiding", priority=0,
                           reason="guiding-mount-not-tracking")
            else:
                msg = ("Auto-recovery: restarted PHD2 guiding "
                       f"({'sent' if ok else 'FAILED, guider unreachable'}). "
                       "If it doesn't lock, calibrate at Dec 0 / the meridian "
                       "by hand.")
                if self._guiding_gate.on_auto_recover(now, ok):
                    await notify(self.config, msg, title="PhotonScript guiding",
                                 priority=1, kind="info")
                else:
                    record(self.config, msg, title="PhotonScript guiding",
                           priority=1, reason="guiding-repeat-held")

        # 3) Priority escalation — auto-recovery didn't take.
        if (self._guiding_alerted and ticks >= GUIDING_ESCALATE_AFTER_TICKS
                and not self._guiding_escalated):
            self._guiding_escalated = True
            msg = (f"STILL not guiding {mins} min into dark after auto-"
                   "recovery; every long sub is trailing. Intervene: "
                   "check the PHD2 guide star + mount tracking, "
                   "recalibrate at the meridian, or re-arm.")
            if self._guiding_gate.on_escalate(now):
                await notify(self.config, msg, title="PhotonScript guiding",
                             priority=2, kind="act", fact="guiding-still")
            else:
                record(self.config, msg, title="PhotonScript guiding",
                       priority=2, reason="guiding-repeat-held")

        # 4) PS-156: unlocked this long = PHD2 failed; the unguided fallback
        # decides (mode alert / auto, once per night)
        from photonscript.scheduler import guide_fallback as gf
        lost_min = (now - self._not_locked_since).total_seconds() / 60
        if gf.mode(self.config) != "off" and lost_min >= gf.after_min(self.config):
            await self.guide_fallback(
                f"PHD2 not locked and guiding for {lost_min:.0f} min "
                f"(state {state or 'unknown'})", source="watchdog")

    async def _restart_guiding(self) -> bool | None:
        """Best-effort stop→start of PHD2 guiding to break a stuck/idle loop.
        Start does NOT force calibration, so PHD2 Auto-restore reuses a good
        calibration when one exists. Never raises.
        PS-154: not while the mount is parked or not tracking (2026-10-06:
        PHD2 lost the star on a parked RC16, RMS 38"). Then it logs, returns
        None and re-arms the one restart so a later tick retries."""
        why = await self._mount_not_tracking()
        if why:
            logger.warning("guider restart skipped: the mount is %s; retrying "
                           "on a later tick", why)
            self.detail = f"guider_start held: mount {why}"
            self._guiding_recovered = False
            return None
        self._guider_hold_logged = False
        try:
            await self._nina("guider_stop")
            await asyncio.sleep(2)
            return await self._nina("guider_start", calibrate=False) is not None
        except Exception as e:  # noqa: BLE001
            logger.warning("guider restart failed: %s", e)
            return False

    async def _reconcile_cooler(self, now: datetime) -> None:
        """Camera-temperature nanny. During the imaging window (cool_lead before
        dark → dawn) every rig's cooler should be ON and targeting the setpoint.
        Only called on a safe RUNNING tick, so "safe → the camera is cold" holds.

        Every tick it RE-ASSERTS the correct setpoint with an instant cool when a
        rig is off or above setpoint — idempotent while a cooler is normally
        pulling down, and the fix for a cooler left ON at the WRONG setpoint (the
        2026-09-26 stuck-at-20°C night). But it only ALERTS when the cooler is
        flat OFF — an unambiguous fault — so it never false-alarms during a normal
        cooldown, and never double-alerts with the telescope-agent cooling
        watchdog, which owns the 'cooler on but 0% power / not cooling' case.
        Fails safe: a rig NINA can't be read is left alone. Disable with
        cooler_nanny=false."""
        if not getattr(self.config, "cooler_nanny", True):
            return
        dusk = self.plan.get("dusk_utc")
        if not dusk:
            return
        try:
            dusk_dt = datetime.fromisoformat(dusk.rstrip("Z"))
        except Exception:  # noqa: BLE001
            return
        lead = int(getattr(self.config, "cool_lead_minutes", 30))
        cold_from = dusk_dt - timedelta(minutes=lead)
        if not (cold_from <= now < self._dawn()):
            return  # outside the cold window — cooler is meant to be off
        tol = float(getattr(self.config, "cooling_tolerance_c", 3.0))
        ramp = float(getattr(self.config, "cool_ramp_minutes", 0.0))
        from photonscript.shared.rigs import (rig_ids, rig_config, rig_setpoint,
                                              nina_cool, nina_camera_info)
        for rig in rig_ids(self.config):
            rc = rig_config(self.config, rig)
            info = await nina_camera_info(rc.nina_base_url)
            if not info:
                continue  # unreachable — don't act or alarm
            temp = info.get("Temperature")
            on = bool(info.get("CoolerOn", False))
            if temp is None:
                continue
            setp = rig_setpoint(self.config, rig)
            too_warm = (float(temp) - setp) > tol
            if not on or too_warm:
                # PS-154: a sequence CoolCamera to another temperature is
                # running. Re-asserting would hold the driver at our setpoint
                # while NINA waits for its own, forever (2026-10-06: item at
                # -10 C, nanny at 0 C every 30 s, no lights all night). Page
                # once and leave that rig alone until the item ends.
                seq_t = await self._running_cool_target(rc.nina_base_url)
                if seq_t is not None and abs(seq_t - setp) > tol:
                    if not self._cooler_fight_alerted.get(rig):
                        self._cooler_fight_alerted[rig] = True
                        await notify(
                            self.config,
                            f"Cooler mismatch on {rig}: NINA's sequence is "
                            f"running Cool Camera to {seq_t:g} C but the "
                            f"configured setpoint is {setp:g} C (sensor "
                            f"{float(temp):.1f} C). PhotonScript is NOT "
                            "re-asserting while that item runs; it waits until "
                            "the sensor is within 1 C of its target and may "
                            "never finish. Fix the sequence or skip the item.",
                            title="PhotonScript cooler", priority=1, kind="act", safety=True)
                    continue
                self._cooler_fight_alerted[rig] = False
                # PS-327: NINA's own dawn warm-up starts a few minutes before
                # the plan's dawn; cooling now would undo it.
                if await self._sequence_warming(rc.nina_base_url):
                    logger.info("cooler nanny: %s is warming on purpose (its "
                                "sequence reached Warm Camera); left alone", rig)
                    continue
                # Re-assert the correct setpoint (idempotent; corrects a wrong one).
                res = await nina_cool(rc.nina_base_url, setp, minutes=ramp)  # instant
                if not (res or {}).get("ok", False):
                    # The command itself failed (NINA error / camera gone):
                    # re-asserting silently would hide it all night.
                    if not self._cooler_cmd_alerted.get(rig):
                        self._cooler_cmd_alerted[rig] = True
                        await notify(
                            self.config,
                            f"Cooler nanny: cool command to {rig} FAILED "
                            f"({(res or {}).get('detail', 'no response')}). Sensor "
                            f"{float(temp):.1f}°C, setpoint {setp:.0f}°C. Subs "
                            "are being shot warm.",
                            title="PhotonScript cooler", priority=1, kind="act", safety=True)
                else:
                    self._cooler_cmd_alerted[rig] = False
                # Still warm this long into the window, cooler on or not: the
                # re-assert isn't taking. Alert once per episode.
                since = self._cooler_warm_since.setdefault(rig, now)
                stuck_min = int(getattr(self.config, "cooler_stuck_minutes", 20))
                if (too_warm and (now - since) >= timedelta(minutes=stuck_min)
                        and not self._cooler_stuck_alerted.get(rig)):
                    self._cooler_stuck_alerted[rig] = True
                    await notify(
                        self.config,
                        f"Cooler nanny: {rig} still {float(temp):.1f}°C after "
                        f"{stuck_min} min (setpoint {setp:.0f}°C, cooler "
                        f"{'ON' if on else 'OFF'}). Re-asserting isn't working; "
                        "subs above the limit are rejected at grading.",
                        title="PhotonScript cooler", priority=1, kind="act", safety=True)
                if not on and not self._cooler_alerted.get(rig):
                    self._cooler_alerted[rig] = True
                    await notify(
                        self.config,
                        f"Cooler nanny: {rig} cooler was OFF in the imaging "
                        f"window — turning it on to {setp:.0f}°C now (instant). "
                        "Subs shot warm won't match the dark library.",
                        title="PhotonScript cooler", priority=1, kind="info")
            elif not too_warm:
                self._cooler_alerted[rig] = False  # at setpoint — re-arm the latches
                self._cooler_stuck_alerted[rig] = False
                self._cooler_cmd_alerted[rig] = False
                self._cooler_warm_since.pop(rig, None)

    async def _running_cool_target(self, base_url: str) -> float | None:
        """PS-154: the Temperature of a CoolCamera that NINA's sequence is
        running right now, else None (idle, another item, unreadable).
        Read only, never raises."""
        try:
            from photonscript.scheduler.sideload import read_sequence_state
            from photonscript.scheduler.where_panel import running_chain
            tree, _err = await asyncio.wait_for(read_sequence_state(base_url), 10)
            chain = running_chain(tree) if tree is not None else []
        except Exception:  # noqa: BLE001
            return None
        for node in reversed(chain):
            name = "".join(str(node.get("Name") or "").lower().split())
            if ("CoolCamera" in str(node.get("$type") or "")
                    or name == "coolcamera"):
                try:
                    return float(node.get("Temperature"))
                except (TypeError, ValueError):
                    return None
        return None

    async def _sequence_warming(self, base_url: str) -> str | None:
        """PS-327: see shared.cooler_recovery.sequence_warming."""
        from photonscript.shared.cooler_recovery import sequence_warming
        return await sequence_warming(base_url)

    async def _mount_not_tracking(self) -> str | None:
        """PS-154: why guiding cannot start now ("parked" / "not tracking"),
        or None when the mount tracks or cannot be read (fail open)."""
        data = await self._nina("mount_info")
        if not isinstance(data, dict):
            return None
        m = data.get("Response", data)
        if not isinstance(m, dict):
            return None
        if m.get("AtPark") is True:
            return "parked"
        trk = m.get("TrackingEnabled", m.get("Tracking"))
        if trk is False:
            return "not tracking"
        return None

    async def _watch_safety_monitor(self, now: datetime, safe: bool | None) -> None:
        """Safety-monitor watchdog. `safe` is True/False when the monitor reads
        cleanly and None when it's UNREADABLE (disconnected/erroring/NINA blip).
        A readable monitor — even reading False (unsafe) — is fine; the danger is
        a monitor that has gone dark, because then nothing here can tell whether
        the roof is open (the 2026-09-26 OSC Alpaca sim that "came off"). Alert
        once after it's been unreadable a few ticks (transient blips filtered),
        reset when it reads cleanly again. Imaging itself still rides NINA's own
        SafetyMonitorCondition regardless."""
        if not getattr(self.config, "safety_monitor_watchdog", True):
            return
        if safe is None:
            self._safety_none_ticks += 1
            if (self._safety_none_ticks >= SAFETY_NONE_ALERT_TICKS
                    and not self._safety_alerted):
                self._safety_alerted = True
                mins = self._safety_none_ticks * TICK_SECONDS // 60
                await notify(
                    self.config,
                    f"Safety monitor UNREADABLE for ~{mins} min — roof gating is "
                    "blind (driver likely disconnected, e.g. the Alpaca monitor "
                    "'came off'). NINA's own SafetyMonitorCondition still gates "
                    "imaging; reconnect the safety monitor.",
                    title="PhotonScript safety", priority=1, kind="act", safety=self._still_dark(datetime.utcnow()))
            return
        # Readable again (True or False) — recover the episode.
        if self._safety_alerted:
            await notify(self.config,
                         "Safety monitor readable again — roof gating restored.",
                         title="PhotonScript safety", kind="info")
        self._safety_none_ticks = 0
        self._safety_alerted = False

    def _record_safety(self, safe, now: datetime) -> None:
        """PS-71: keep a transition log of the monitor so grading can reject
        lights shot while it read unsafe. Never raises."""
        try:
            from photonscript.shared.safety_history import record
            record(self.config, safe, now=now)
        except Exception as e:  # noqa: BLE001
            logger.debug("safety history: %s", e)

    async def _crosscheck_unsafe(self, now: datetime) -> str | None:
        """PS-1 cross-check, observe only. Called once when NINA #1 first
        reads unsafe in an episode: read NINA #2's safety monitor (the same
        AARO device through its own driver) once. NINA #2 safe while NINA #1
        reads unsafe = "suspect" (NINA #1's driver or connection, not
        weather); NINA #2 unsafe = "agree"; unreadable = "unverified".
        safety_crosscheck: off | log (one events line) | alert (also one push
        a night on a suspect). Never changes the pause, park or resume.
        Returns the verdict, or None when off."""
        mode = str(getattr(self.config, "safety_crosscheck", "log")
                   or "off").strip().lower()
        if mode not in ("log", "alert"):
            return None
        other = None
        try:
            from photonscript.shared.rigs import PIGGYBACK, rig_config
            base = (rig_config(self.config, PIGGYBACK).nina_base_url
                    or "").rstrip("/")
            if base:
                async with httpx.AsyncClient(timeout=5) as client:
                    r = await client.get(base + NINA_PATHS["safety"][0])
                    r.raise_for_status()
                    data = r.json()
                payload = data.get("Response", data) if isinstance(data, dict) else {}
                if isinstance(payload, dict) and payload.get("Connected"):
                    other = bool(payload.get("IsSafe", False))
        except Exception as e:  # noqa: BLE001 - NINA #2 down = unverified
            logger.debug("safety cross-check: NINA #2 unreadable: %s", e)
        verdict = ("suspect" if other is True else
                   "agree" if other is False else "unverified")
        try:
            from photonscript.shared.night_events import events_path
            from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
            append_jsonl(events_path(self.config, night_of(self.config, now)),
                         {"t": iso_z(now), "rig": "rc16", "src": "safety",
                          "kind": "crosscheck", "value": verdict,
                          "piggyback_safe": other})
        except Exception as e:  # noqa: BLE001
            logger.debug("safety cross-check log: %s", e)
        if verdict == "suspect":
            logger.warning("safety cross-check: NINA #1 unsafe but NINA #2 "
                           "safe at %s", now.isoformat())
            if mode == "alert":
                from photonscript.shared.phd2_store import night_of
                night = night_of(self.config, now)
                if getattr(self, "_crosscheck_alerted", None) != night:
                    self._crosscheck_alerted = night
                    await notify(
                        self.config,
                        f"Safety cross-check at {now:%H:%M}Z: NINA #1 reads "
                        "UNSAFE but NINA #2 reads SAFE on the same AARO "
                        "monitor. Likely NINA #1's driver or connection, not "
                        "weather. Observe only: nothing was changed. Check "
                        "/api/safety/night.",
                        title="PhotonScript safety", kind="act")
        return verdict

    async def _is_safe(self) -> bool | None:
        data = await self._nina("safety")
        if data is None:
            return None
        payload = data.get("Response", data)
        if not payload.get("Connected", False):
            return None
        return bool(payload.get("IsSafe", False))

    def _dropout_grace_s(self) -> int:
        try:
            return max(0, int(getattr(self.config, "safety_dropout_grace_s", 60)))
        except (TypeError, ValueError):
            return 60

    def _dropout_acts(self) -> bool:
        """True when a dropout past the grace counts as unsafe
        (safety_dropout_action "unsafe", an opt-in). "alert" (the default,
        and any other value) = push only, the reading stays unknown (the
        armer before the grace existed: never stops / parks on a blind
        monitor)."""
        act = str(getattr(self.config, "safety_dropout_action", "alert")
                  or "alert").strip().lower()
        return act == "unsafe"

    def _dropout_event(self, value: str, detail: str, now: datetime,
                       **extra) -> None:
        try:
            from photonscript.shared.night_events import events_path
            from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
            append_jsonl(events_path(self.config, night_of(self.config, now)),
                         {"t": iso_z(now), "rig": "rc16", "src": "safety",
                          "kind": "safety_dropout", "value": value,
                          "detail": detail, **extra})
        except Exception as e:  # noqa: BLE001 - logging must never break a tick
            logger.debug("safety dropout event: %s", e)

    async def _effective_safe(self, raw: bool | None, now: datetime) -> bool | None:
        """Safety dropout grace. raw = _is_safe(): True / False from a
        connected monitor, None when unreadable. Returns what the unsafe
        reactions act on:

          raw True / False   returned as is, at once (a real reported unsafe
                             is never delayed); ends a dropout episode
          raw None           a dropout. Inside the grace (or before
                             SAFETY_DROPOUT_MIN_READS reads in a row): None,
                             which no reaction treats as unsafe. Past it:
                             False when safety_dropout_action is "unsafe",
                             else None; one priority push either way.

        Logs the start and the end of every dropout (logger + run event kind
        safety_dropout). Never raises."""
        grace = self._dropout_grace_s()
        if raw is not None:
            if self._dropout_since is not None:
                secs = int((now - self._dropout_since).total_seconds())
                msg = (f"safety dropout END at {now:%H:%M:%S}Z after {secs} s "
                       f"({self._dropout_reads} unreadable read(s)); monitor "
                       f"reads {'SAFE' if raw else 'UNSAFE'}"
                       + ("; it had outlasted the grace" if self._dropout_over
                          else "; inside the grace, nothing was done"))
                logger.warning(msg)
                self._dropout_event("end", msg, now, seconds=secs,
                                    reads=self._dropout_reads,
                                    over_grace=self._dropout_over, safe=raw)
            self._dropout_since = self._dropout_last = None
            self._dropout_reads = 0
            self._dropout_over = False
            return raw
        if (self._dropout_last is not None
                and (now - self._dropout_last).total_seconds() > SAFETY_DROPOUT_GAP_S):
            # reads this far apart are not one dropout (armer idle between)
            self._dropout_since = None
            self._dropout_reads = 0
            self._dropout_over = False
        self._dropout_last = now
        self._dropout_reads += 1
        if self._dropout_since is None:
            self._dropout_since = now
            msg = (f"safety dropout START at {now:%H:%M:%S}Z: the safety monitor "
                   f"is unreadable ({self.detail or 'no reading'}); grace "
                   f"{grace} s before it counts as "
                   f"{'UNSAFE' if self._dropout_acts() else 'an alert'}")
            logger.warning(msg)
            self._dropout_event("start", msg, now, grace_s=grace)
        held = (now - self._dropout_since).total_seconds()
        over = held >= grace and (grace == 0
                                  or self._dropout_reads >= SAFETY_DROPOUT_MIN_READS)
        if not over:
            return None
        if not self._dropout_over:
            self._dropout_over = True
            acts = self._dropout_acts()
            msg = (f"Safety monitor UNREADABLE for {int(held)} s "
                   f"({self._dropout_reads} reads), past the {grace} s dropout "
                   "grace: "
                   + ("treated as UNSAFE (the normal unsafe pause / park path). "
                      if acts else "alert only (safety_dropout_action alert). ")
                   + "NINA's own SafetyMonitorCondition still gates imaging; "
                   "reconnect the safety monitor in NINA.")
            logger.warning("safety dropout OVER GRACE: %s", msg)
            self._dropout_event("over_grace", msg, now, seconds=int(held),
                                reads=self._dropout_reads, acts=acts)
            if getattr(self.config, "safety_monitor_watchdog", True):
                # the watchdog's own ~3 min "UNREADABLE" push would repeat this;
                # its "readable again" push still closes the episode
                self._safety_alerted = True
            try:
                # PS-212: a safety act while it is dark; past astro dawn (the
                # dawn shutdown disconnects NINA, 2026-10-21/22/23 06:0x) the
                # roof gates nothing more: an act, held after the cutoff
                await notify(self.config, msg, title="PhotonScript safety",
                             priority=1, kind="act", safety=self._still_dark(now))
            except Exception as e:  # noqa: BLE001
                logger.warning("safety dropout push failed: %s", e)
        return False if self._dropout_acts() else None

    def _still_dark(self, now: datetime) -> bool:
        """PS-212: before tonight's astro dawn (unknown: True). A safety
        monitor push is a safety act only while the roof gates imaging."""
        try:
            return now < self._dawn()
        except Exception:  # noqa: BLE001
            return True

    def _dawn(self) -> datetime:
        return datetime.fromisoformat(self.plan["dawn_utc"].rstrip("Z"))

    # -- dawn flat window (PS-36) ----------------------------------------------

    def _dawn_flats_expected(self) -> bool:
        """Will either rig shoot dawn sky flats? RC16: its End-area flats
        (dawn_flats_enabled). Piggyback: the NINA #2 companion always carries
        an OSC dawn-flat set when it is dispatched."""
        cfg = self.config
        # 2026-10-21: flats_when=dusk shoots no dawn sky flats on either rig
        from photonscript.scheduler.calibration import flats_when
        if flats_when(cfg) == "dusk":
            return False
        rc16 = bool(getattr(cfg, "dawn_flats_enabled", True))
        pb = bool(getattr(cfg, "piggyback_enabled", False)
                  and getattr(cfg, "piggyback_calibrate_on_arm", True))
        return rc16 or pb

    async def _dawn_flats_hold_paused(self, now: datetime) -> bool:
        """PS-294: paused (roof closed) past astro dawn + 30. True = hold the
        dawn shutdown this tick. The RC16 End area now waits for the roof
        before its dawn flats (dawn_flats_wait_for_roof), so while the flat
        window lasts (_shutdown_due_at) keep NINA running: if the roof opens,
        hand over to RUNNING, whose dawn branch holds the shutdown for the
        flats as on a clear night. Before PS-294 the shutdown ran here at
        once, 16 min before the RC16's first flat window (2026-12-02 and
        12-03: stopped 06:04, window 06:20). No hold when the armer stopped
        NINA itself (nothing left running to shoot) or the wait is off."""
        if (not getattr(self.config, "dawn_flats_wait_for_roof", True)
                or self._unsafe_stopped):
            return False
        try:
            due = self._shutdown_due_at()
        except Exception as e:  # noqa: BLE001 - never block the shutdown
            logger.warning("dawn flat hold: no shutdown time (%s)", e)
            return False
        if now >= due:
            return False
        safe = await self._is_safe()
        self._record_safety(safe, now)
        await self._story("roof", now, safe)
        if safe is True:
            self._unsafe_since = self._safe_since = None
            self._set_state("RUNNING", f"Roof open at dawn: flats, shutdown "
                                       f"held until {due:%H:%M}Z")
            await notify(self.config,
                         "Roof open at dawn: the RC16 dawn flats can run. "
                         f"Dawn shutdown held until {due:%H:%M}Z.",
                         title="PhotonScript flats", kind="info")
            return True
        hold = (f"Dawn while paused: shutdown held until {due:%H:%M}Z "
                "in case the roof opens for the dawn flats")
        if self.detail != hold:
            self._set_state("PAUSED_UNSAFE", hold)
        return True

    def _morning_twilight(self, plan: dict) -> tuple:
        """(nautical dawn, sunrise) as naive-UTC datetimes for the armed night.
        From the plan when present; plans saved before PS-36 lack them, so
        compute once (cached per dawn). Either may be None."""
        def _parse(v):
            try:
                return datetime.fromisoformat(v.rstrip("Z")) if v else None
            except (TypeError, ValueError):
                return None
        naut, rise = _parse(plan.get("naut_dawn_utc")), _parse(plan.get("sunrise_utc"))
        if naut is not None:
            return naut, rise
        dawn_s = plan.get("dawn_utc")
        cache = getattr(self, "_twilight_cache", None)
        if cache and cache[0] == dawn_s:
            return cache[1], cache[2]
        naut = rise = None
        try:
            from photonscript.scheduler.night_plan import compute_night_times
            dawn = datetime.fromisoformat(dawn_s.rstrip("Z"))
            # compute_night_times scans 23:00Z on the given date + 15 h
            tw = compute_night_times(self.config.get_observatory(),
                                     dawn - timedelta(days=1))
            naut, rise = tw.get("naut_dawn"), tw.get("sunrise")
            if naut is not None and not (dawn < naut < dawn + timedelta(hours=2)):
                naut = None  # wrong night: fall back to the astro-dawn rule
        except Exception as e:  # noqa: BLE001
            logger.warning("nautical dawn lookup failed: %s", e)
        self._twilight_cache = (dawn_s, naut, rise)
        return naut, rise

    def _shutdown_due_at(self, plan: dict | None = None) -> datetime:
        """When the positive dawn shutdown fires.

        Base rule: astro dawn + 30 min. But both rigs' dawn flats open at
        nautical dawn + 5, and at AARO nautical dawn is 28-37 min after astro
        dawn, so the base rule ALWAYS parked the mount and cut both coolers
        before a single flat (2026-09-26: shutdown 12:18Z, flat window 12:20Z).
        When dawn flats are expected, wait until nautical dawn + 5 +
        dawn_flats_window_min (capped at sunrise). The RC16 End area parks and
        warms itself when its flats finish; this is the backstop."""
        plan = self.plan if plan is None else plan
        dawn = datetime.fromisoformat(plan["dawn_utc"].rstrip("Z"))
        base = dawn + timedelta(minutes=30)
        win = int(getattr(self.config, "dawn_flats_window_min", 40))
        if win <= 0 or not self._dawn_flats_expected():
            return base
        naut, rise = self._morning_twilight(plan)
        if naut is None:
            return base
        # 2026-10-24: the dawn flats follow the sun-altitude plan
        # (flat_plan.py), which may run to sunrise +
        # flats_dawn_end_after_sunrise_min (the roof stays open to about
        # sunrise + 30 on clear mornings). The backstop waits for the stored
        # plan's end + DAWN_FLAT_END_MARGIN_MIN (both rigs' flat blocks end
        # by themselves at their stops), never past that hard end + margin;
        # with no stored plan, the hard end + margin. Without a sunrise the
        # old rule (nautical dawn + 5 + dawn_flats_window_min).
        from photonscript.scheduler.calibration import DAWN_FLAT_END_MARGIN_MIN
        margin = timedelta(minutes=DAWN_FLAT_END_MARGIN_MIN)
        if rise is None or rise <= naut:
            return max(base, naut + timedelta(minutes=5 + win))
        hard = rise + timedelta(minutes=int(getattr(
            self.config, "flats_dawn_end_after_sunrise_min", 20) or 0))
        end = hard
        try:
            from photonscript.scheduler import flat_plan as fp
            fpl = fp.load_plan(self.config, plan.get("night_of") or "", "dawn")
            if fpl and fpl.get("end"):
                end = min(hard, fpl["end"])
            elif fpl:
                end = naut   # nothing planned at dawn: no flat wait
        except Exception as e:  # noqa: BLE001
            logger.debug("dawn flat plan unavailable: %s", e)
        return max(base, end + margin)

    # -- dispatch -----------------------------------------------------------------

    def _dispatch(self) -> bool:
        """Generate, lint, gate and write tonight's sequence (remainder-aware).

        The planner reads each project's acquired counts, so a re-dispatch
        after a pause only schedules what's still missing.

        PS-197 dispatch gate (scheduler/dispatch_gate.py): every night is
        checked against the ARMED guiding mode before it is written (and so
        before any NINA #1 load: arm, resume, restart, unguided fallback,
        deep). An ERROR refuses it; the same goals are planned again in
        split mode once, and that night is used when it is clean (the
        alert says so). Otherwise nothing is written, the caller does not
        load NINA #1, and self.detail carries the reason.
        """
        now = datetime.utcnow()
        self._gate_alert = None
        # 2026-10-16: an unguided night on an empty TPoint model trails
        pf = self._tpoint_preflight("dispatch", now)
        if pf and pf.get("enforced"):
            self.detail = (f"TPoint preflight blocked the night: {pf.get('fix')}; "
                           "NINA #1 not loaded (re-arm when fixed, or Arm anyway "
                           "(TPoint loaded) when it is loaded by hand)")
            self._persist()
            return False
        built = self._build_night(now)
        if built is None:
            return False
        gate = self._gate_verdict(built)
        action = "ok"
        if not gate["ok"]:
            first = gate
            self._gate_event("refused", first)
            planned_mode = built["plan_info"].get("mode") or "split"
            fb = (self._build_night(now, night_mode="split", recipe=False)
                  if planned_mode != "split" else None)
            if fb is not None:
                gate = self._gate_verdict(fb)
            if fb is None or not gate["ok"]:
                why = "; ".join(first["errors"])
                if planned_mode == "split":
                    tail = ""
                elif fb is None:
                    tail = "; a split plan of the same goals could not be built"
                else:
                    tail = ("; a split plan of the same goals was refused too: "
                            + "; ".join(gate["errors"]))
                self.last_gate = {**first, "ok": False, "level": "ERROR",
                                  "at": now.isoformat() + "Z",
                                  "night": self.plan.get("night_of"),
                                  "action": "refused",
                                  "line": f"ERROR, NINA #1 not loaded: {why}{tail}"}
                self._gate_event("failed", self.last_gate)
                self.detail = (f"dispatch gate refused the night ({why}{tail}); "
                               "NINA #1 not loaded")
                self._persist()
                return False
            built = fb
            self._gate_alert = (
                f"Dispatch gate refused tonight's {planned_mode} plan "
                f"({'; '.join(first['errors'])}). Loading a split plan of the "
                f"same goals instead ({', '.join(fb['names']) or 'none'}): "
                f"{gate['line']}.")
            gate = {**gate, "fallback_from": {"mode": planned_mode,
                                              "errors": first["errors"]},
                    "line": f"fell back to split ({planned_mode} refused: "
                            f"{'; '.join(first['errors'])}): {gate['line']}"}
            action = "fallback"
        self.last_gate = {**gate, "at": now.isoformat() + "Z",
                          "night": self.plan.get("night_of"), "action": action}
        self._gate_event(action, self.last_gate)
        targets, plan_info = built["targets"], built["plan_info"]
        self.last_dispatch_targets = built["names"]
        # TPoint coverage: tonight's windows in empty / thin model cells
        self._tpoint_coverage_check(targets, now)
        out = (Path.cwd() / "sequences"
               / f"PhotonScript_{self.plan['night_of']}_{now:%H%M}.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(built["content"])
        self.sequence_path = out
        self._save_dawn_flat_plan(built.get("seq"))
        # deep night: the mode and pick this dispatch planned (plan snapshot
        # and the morning report's "Deep night on ..." line)
        if plan_info.get("mode"):
            self.plan["night_mode"] = {"mode": plan_info.get("mode"),
                                       "source": plan_info.get("mode_source"),
                                       "deep_pick": plan_info.get("deep_pick"),
                                       "note": plan_info.get("deep_note")}
            from photonscript.scheduler.deep_night import record_dispatch
            record_dispatch(self.config, self.plan["night_of"], plan_info, now)
        # 2026-10-25: RC16 narrowband not scheduled on an unguided night
        # (rc16_narrowband_requires_guided), with the reason, in the plan
        self.plan["rc16_nb_unguided"] = list(plan_info.get("rc16_nb_unguided") or [])
        if plan_info.get("rc16_nb_note"):
            logger.info("Plan: %s", plan_info["rc16_nb_note"])
        # 2026-10-25 moon fill: the Piggy-driven night this dispatch planned
        self.plan["moon_fill"] = plan_info.get("moon_fill")
        self.plan["moon_fill_note"] = plan_info.get("moon_fill_note")
        if plan_info.get("moon_fill_note"):
            logger.info("Plan: %s", plan_info["moon_fill_note"])
        # 2026-11-21 gap fill: which goal fills which RC16 gap
        self.plan["gap_fill"] = list(plan_info.get("gap_fill") or [])
        self.plan["gap_fill_note"] = plan_info.get("gap_fill_note")
        if plan_info.get("gap_fill_note"):
            logger.info("Plan: %s", plan_info["gap_fill_note"])
        # 2026-10-26: "imaging now" and the dashboard read the targets this
        # dispatch loaded, not the arm's list (2026-10-25: "0 target(s)
        # ... on ?" while the RC16 imaged Heart Nebula)
        self._plan_view(targets, now, source="dispatch")
        self._persist()
        try:
            from photonscript.scheduler.runs import save_plan_snapshot
            save_plan_snapshot(self.config, self.plan["night_of"],
                               self.plan, targets)
        except Exception as e:  # noqa: BLE001
            logger.warning("Plan snapshot failed: %s", e)
        return True

    def _plan_view(self, targets, now: datetime, source: str) -> bool:
        """Merge the target view (targets, schedule, stats) of planner
        targets into self.plan (night_plan.dispatched_view). source:
        "dispatch" | "replan". Never raises; False when it failed."""
        try:
            from photonscript.scheduler.night_plan import dispatched_view
            view = dispatched_view(self.config, self.plan, targets, now)
        except Exception as e:  # noqa: BLE001
            logger.warning("plan view (%s) not refreshed: %s", source, e)
            return False
        self.plan.update(view)
        self.plan["view_source"] = {"source": source, "at": _iso(now)}
        return True

    def _replan_view(self, now: datetime, fp: str | None) -> None:
        """Re-plan tonight's targets from the stored goals (the arm's
        planner path, no file written) into self.plan, with the Piggy
        lengths. Blocking: run in a thread."""
        from photonscript.scheduler.target_planner import (
            create_project_from_target, plan_night_sequence, plan_with_info)
        from photonscript.shared.astronomy import get_seasonal_targets
        projects = _active_projects()
        if not projects:
            projects = [create_project_from_target(t)
                        for t in get_seasonal_targets(now.month)]
        targets, info = plan_with_info(plan_night_sequence, projects, self.config,
                                       now, guided=self._use_guiding())
        if self._plan_view(targets, now, source="replan"):
            self.plan["rc16_nb_unguided"] = list(info.get("rc16_nb_unguided") or [])
            for k in ("rc16_nb_note", "moon_fill", "moon_fill_note",
                      "gap_fill_note"):
                self.plan[k] = info.get(k)
            self.plan["gap_fill"] = list(info.get("gap_fill") or [])
            self._piggy_lengths(targets, projects)
        self.plan["goals_fp"] = fp

    async def _refresh_plan_if_goals_changed(self, now: datetime) -> bool:
        """2026-10-26: while ARMED before pre-config, a goal changed since
        the plan was built (2026-10-25: Heart Nebula patched to Ha at 22:50Z,
        armed 22:24Z) re-plans tonight's targets, so the evening heads-up
        says what pre-config will load (and goes out again when it was
        already sent: night_story.plan_signature). True when re-planned."""
        if not self.plan.get("night_of") or "error" in self.plan:
            return False
        fp = await asyncio.to_thread(goals_fingerprint)
        if fp is None or fp == self.plan.get("goals_fp"):
            return False
        try:
            await asyncio.to_thread(self._replan_view, now, fp)
        except Exception as e:  # noqa: BLE001
            logger.warning("re-plan after a goal change failed: %s", e)
            self.plan["goals_fp"] = fp   # one try per change
            return False
        logger.info("Goals changed since the arm: tonight re-planned (%s)",
                    ", ".join(self.plan.get("targets") or []) or "no targets")
        self._persist()
        return True

    def _build_night(self, now: datetime, night_mode: str | None = None,
                     recipe: bool = True) -> dict | None:
        """Plan, generate and lint tonight's RC16 night (no file written).
        night_mode: None = config / tonight's override; "split" for the
        dispatch gate's fallback. Returns {"content", "targets",
        "plan_info", "names", "use_guiding", "armed_guided", "u_dither",
        "guided_targets"}, or None with self.detail set (no targets, or the
        lint failed)."""
        from photonscript.shared.astronomy import get_seasonal_targets
        from photonscript.shared.localtime import to_local
        from photonscript.scheduler.target_planner import (
            apply_guiding, cap_unguided, create_project_from_target,
            plan_night_sequence, plan_with_info)
        from photonscript.scheduler.nina_sequence import build_sequence_for_night
        from photonscript.scheduler.nina_sequence_json import generate_nina_json
        from photonscript.scheduler.sequence_lint import lint

        # Prefer stored projects (priority + budgets); fall back to seasonal
        try:
            from photonscript.scheduler.app import get_store
            projects = [p for p in get_store().projects.values() if p.active]
        except Exception:  # noqa: BLE001
            projects = []
        if not projects:
            projects = [create_project_from_target(t)
                        for t in get_seasonal_targets(now.month)]

        # PS-197: the arm's guiding mode goes into the planner, so every
        # planner mode (split, deep, the split around a deep pick) returns
        # targets that carry it; applied again for a planner stand-in
        armed_guided = self._use_guiding()
        targets, plan_info = plan_with_info(plan_night_sequence, projects,
                                            self.config, now,
                                            guided=armed_guided,
                                            night_mode=night_mode)
        names = [str(getattr(t, "name", "?")) for t in targets or []]
        if night_mode is None:
            self.last_dispatch_targets = names
        if not targets:
            self.detail = "No targets with remaining subs visible tonight"
            return None
        apply_guiding(targets, armed_guided)
        # PS-85: per-block guiding (tonight's decisions plus history); may
        # turn blocks, or a whole target, unguided
        if armed_guided:
            self._apply_block_decisions(targets)
        use_guiding = any(t.start_guiding for t in targets)
        # PS-66: unguided targets get the sub-length cap (same integration).
        # Here, after guiding is resolved, so fallback_unguided's re-dispatch
        # is capped too.
        from photonscript.scheduler.elong_probe import cap_exempt
        cap_unguided(targets, getattr(self.config, "unguided_max_exposure_s", 300),
                     exempt=cap_exempt(self.config))   # PS-314: the probe's 2x subs
        if self._fallback_night and self._fallback_night == self.plan.get("night_of"):
            # PS-156: the fallback's remainder, per filter at the proven length
            from photonscript.scheduler.guide_fallback import cap_targets
            cap_targets(self.config, targets)
        # 2026-10-26: the first guided night with this guide camera shoots
        # its RC16 subs short until the guiding test passes
        # (scheduler/guided_commission.py; act mode only)
        try:
            from photonscript.scheduler.guided_commission import cap_for_test
            gc_notes = cap_for_test(self.config, targets, self.plan.get("night_of"),
                                    use_guiding)
            if gc_notes:
                plan_info["guided_commission_cap"] = gc_notes
        except Exception as e:  # noqa: BLE001 - never fail a dispatch over it
            logger.warning("guided commissioning cap skipped: %s", e)
        # learned unguided limits per sky region: advise records them in the
        # plan; apply cuts the unguided sets (a hand-set override wins)
        self._unguided_limits(targets, projects, now)
        # Piggy core 2026-10-14: per-target Piggy-600 lengths (a goal's "OSC"
        # override, piggy_core_length apply) for the companion
        self._piggy_lengths(targets, projects)
        # (the sub doctor's caps.json cap is retired: the night pilot's
        # tonight-only goal overrides are the one sub cap, 2026-10-13)
        # PS-144: a one-shot focus-offset calibration first, inside the same
        # night sequence (focus_calibration_tonight; reset after the start)
        self._focus_cal_field = None
        seq_targets = list(targets)
        if bool(getattr(self.config, "focus_calibration_tonight", False)):
            done = self._focus_cal_tonight()
            if done:
                # PS-152: one calibration per night. A re-dispatch (unsafe
                # pause, resume, recalibration, restart) never repeats it,
                # even if the flag is back on (e.g. the .env reset failed and
                # the service restarted)
                logger.info("Focus calibration already %s tonight (%s): not "
                            "repeated", done.get("status"), done.get("container"))
            else:
                cal = self._focus_calibration_target(now)
                if cal is not None:
                    seq_targets.insert(0, cal)
        seq = build_sequence_for_night(
            f"PhotonScript_{self.plan['night_of'].replace('-', '')}", seq_targets)

        # Dusk gate in local time (DST-aware); skip if dusk already past
        dusk = datetime.fromisoformat(self.plan["dusk_utc"].rstrip("Z"))
        if now < dusk:
            seq.wait_until_local = to_local(self.config, dusk).strftime("%H:%M:%S")

        if use_guiding and recipe:
            # 2026-10-28: the guider commissioning recipe calibrates in the
            # PS-93 slot (its guide-star check rides there): ask for one
            try:
                from photonscript.scheduler.guider_night import want_calibration
                if want_calibration(self.config, self._recipe_tonight()):
                    from photonscript.scheduler import phd2_calibration as _pc
                    _pc.set_request(self.config, "guider_commission")
            except Exception as e:  # noqa: BLE001 - never fail a dispatch over it
                logger.warning("guider commissioning calibration request: %s", e)
        cal_field = (self._calibration_slot(targets, now)   # PS-296: PHD2 only
                     if use_guiding and uses_phd2(self.config) else None)
        u_dither = self._unguided_dither()   # PS-66: Direct Guider dithers
        content = generate_nina_json(seq, cal_field=cal_field,
                                     unguided_dither=u_dither)
        result = lint(json.loads(content), guided=use_guiding,
                      unguided_dither=u_dither)
        # PS-197: lint ERRORs go to the dispatch gate (refuse, split fallback)
        lint_errors = [f.detail for f in result.findings if f.level == "ERROR"]
        # PS-181: the armed recipe's one-shot test first (falls back to the
        # normal plan above when it does not build or lint)
        if recipe and not lint_errors:
            content = self._recipe_content(content, seq.name, use_guiding,
                                           u_dither, now)
        else:
            self._recipe_pending = None
        return {"content": content, "targets": targets, "plan_info": plan_info,
                "seq": seq,
                "names": names, "use_guiding": use_guiding,
                "armed_guided": armed_guided, "u_dither": u_dither,
                "lint_errors": lint_errors,
                "guided_targets": [t.name for t in targets if t.start_guiding]}

    def _save_dawn_flat_plan(self, seq) -> None:
        """2026-10-24: store this night's dawn flat plan (the same plan the
        sequence's End area and the companion follow) for the backstop
        (_shutdown_due_at) and the dawn window report. Best effort."""
        if seq is None:
            return
        try:
            from photonscript.scheduler import flat_plan as fp
            from photonscript.scheduler.calibration import (
                dawn_flat_plan, osc_dawn_wanted)
            from photonscript.scheduler.nina_sequence_json import dawn_flat_filters
            night = self.plan.get("night_of")
            filters = [f.value for f in dawn_flat_filters(seq, self.config)]
            osc = osc_dawn_wanted(self.config)
            p = dawn_flat_plan(self.config, filters, osc, night=night)
            old = fp.load_plan(self.config, night, "dawn") or {}
            fp.save_plan(self.config, p, dispatched={"rc16": True, "piggyback": osc},
                         **({"reported": old["reported"]} if old.get("reported") else {}))
        except Exception as e:  # noqa: BLE001
            logger.warning("dawn flat plan not saved: %s", e)

    def _gate_verdict(self, built: dict) -> dict:
        """PS-197: the dispatch gate (scheduler/dispatch_gate.py) on a built
        night, against the ARMED guiding mode."""
        from photonscript.scheduler import dispatch_gate
        bad = list(built.get("lint_errors") or [])
        try:
            seq = json.loads(built["content"])
        except (TypeError, ValueError) as e:
            seq = {}
            bad.append(f"not JSON: {e}")
        return dispatch_gate.check(
            seq, guided=built["armed_guided"],
            unguided_dither=built["u_dither"],
            guided_targets=built["guided_targets"], lint_errors=bad,
            mode=(built["plan_info"] or {}).get("mode"))

    def _gate_event(self, value: str, verdict: dict) -> None:
        """One kind "dispatch_gate" line in runs/<night>_events.jsonl
        (ok | refused | fallback | failed). Never raises."""
        try:
            from photonscript.shared.night_events import events_path
            from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
            now = datetime.utcnow()
            append_jsonl(events_path(self.config, night_of(self.config, now)),
                         {"t": iso_z(now), "rig": "rc16", "src": "photonscript",
                          "kind": "dispatch_gate", "value": value,
                          "detail": verdict.get("line"),
                          "errors": verdict.get("errors") or [],
                          "guided": verdict.get("guided"),
                          "mode": verdict.get("mode")})
        except Exception as e:  # noqa: BLE001
            logger.warning("dispatch gate event (%s) not logged: %s", value, e)
        (logger.info if value == "ok" else logger.warning)(
            "dispatch gate %s: %s", value, verdict.get("line"))

    async def _send_gate_alert(self) -> None:
        """PS-197: the gate refused the planned night and the split fallback
        is being loaded: one priority push saying so. Never raises."""
        msg, self._gate_alert = getattr(self, "_gate_alert", None), None
        if not msg:
            return
        try:
            await notify(self.config, msg, title="PhotonScript dispatch gate",
                         priority=1, kind="act")
        except Exception as e:  # noqa: BLE001
            logger.warning("dispatch gate push failed: %s", e)

    def _tpoint_preflight(self, phase: str, now: datetime | None = None) -> dict | None:
        """2026-10-16 TPoint / ProTrack preflight (scheduler/tpoint_preflight.py):
        read TPoint's files, keep the verdict for the Arm card and
        /api/arm, save it, and log a run event at arm, on a changed level
        and on every enforced block. Never raises."""
        try:
            from photonscript.scheduler import tpoint_preflight as tpp
            if tpp.mode(self.config) == "off":
                self.tpoint_pf = None
                return None
            prev = getattr(self, "tpoint_pf", None)
            rec = tpp.evaluate(self.config, guided=self._use_guiding(),
                               recipe=getattr(self, "recipe", None),
                               override=bool(getattr(self, "tpoint_override", False)),
                               now=now)
            rec["night"] = self.plan.get("night_of")
            self.tpoint_pf = {**tpp.compact(rec), "phase": phase}
            tpp.save(self.config, self.tpoint_pf)
            if (phase == "arm" or rec.get("enforced")
                    or (prev or {}).get("level") != rec.get("level")):
                tpp.event(self.config, rec, phase, now)
            (logger.warning if rec["level"] != "ok" else logger.info)(
                "TPoint preflight (%s): %s", phase, rec.get("line"))
            return rec
        except Exception as e:  # noqa: BLE001
            logger.warning("TPoint preflight (%s) failed: %s", phase, e)
            return None

    async def _tpoint_preflight_at_arm(self) -> None:
        """The arm-time preflight and its push (unguided only: an empty
        model is a priority-1 page with the fix). Never raises."""
        rec = self._tpoint_preflight("arm")
        if not rec:
            return
        try:
            from photonscript.scheduler import tpoint_preflight as tpp
            if rec.get("level") != "ok" and rec.get("action") != "info":
                self.detail = f"{self.detail} | TPoint preflight {rec['line']}"
            self._persist()
            msg = tpp.push_text(rec)
            if msg:
                await notify(self.config, msg, title=tpp.PUSH_TITLE,
                             priority=1 if rec.get("level") == "block" else 0, kind="act" if rec.get("level") == "block" else "info")
        except Exception as e:  # noqa: BLE001
            logger.warning("TPoint preflight push failed: %s", e)

    async def _mount_link_held(self) -> bool:
        """PS-322 (scheduler/mount_link.py): True when NINA #1 cannot connect
        the mount, so nothing is loaded. ARMED stays ARMED and _tick tries
        again; every other caller keeps its own failure handling."""
        from photonscript.scheduler import mount_link as ml
        night = (getattr(self, "plan", None) or {}).get("night_of")
        rec = await ml.before_dispatch(self.config, self, self._mount_link_mem, night=night)
        if rec["state"] != "held":
            self._mount_hold_until = None
            return False
        now = datetime.utcnow()
        self._mount_hold_until = now + timedelta(minutes=ml.RETRY_MIN)
        if self.state == "ARMED":
            self._set_state("ARMED", f"Waiting for the mount, next try "
                                     f"{self._mount_hold_until:%H:%M}Z. {rec['detail']}")
        else:
            self.detail = rec["detail"]
        return True

    async def _focuser_shared_check(self, phase: str) -> dict | None:
        """PS-326 (scheduler/focuser_shared.py): are NINA #1 and NINA #2 on
        the same focuser? Keeps the record for /api/arm and logs a run event
        unless they are separate. None = off / one rig. Never raises."""
        try:
            from photonscript.scheduler import focuser_shared as fsh
            rec = await fsh.check(self.config, connect=phase != "arm")
            if rec is None:
                self.focuser_shared = None
                return None
            night = (getattr(self, "plan", None) or {}).get("night_of")
            self.focuser_shared = {**rec, "phase": phase, "night": night}
            if rec["verdict"] != "separate":
                fsh.event(self.config, rec, phase, night)
            (logger.info if rec["verdict"] == "separate" else logger.warning)(
                "Focuser check (%s): %s", phase, rec["line"])
            return rec
        except Exception as e:  # noqa: BLE001
            logger.warning("Focuser check (%s) failed: %s", phase, e)
            return None

    async def _focuser_shared_at_arm(self) -> None:
        """The arm-time check and its page, hours before dark. Never raises."""
        rec = await self._focuser_shared_check("arm")
        try:
            from photonscript.scheduler import focuser_shared as fsh
            msg = fsh.push_text(rec)
            if msg:
                await notify(self.config, msg, title=fsh.PUSH_TITLE,
                             priority=1, kind="act")
        except Exception as e:  # noqa: BLE001
            logger.warning("Focuser check push failed: %s", e)

    def _focuser_shared_status(self) -> dict | None:
        """PS-326: the last focuser check, this night only."""
        rec = getattr(self, "focuser_shared", None)
        if not rec or rec.get("night") != self.plan.get("night_of"):
            return None
        return {k: rec.get(k) for k in ("verdict", "level", "enforced", "line",
                                        "fix", "phase", "at")}

    def _tpoint_pf_status(self) -> dict | None:
        """The preflight record for the Arm card (this night only)."""
        pf = getattr(self, "tpoint_pf", None)
        if not pf or pf.get("night") != self.plan.get("night_of"):
            return None
        return pf

    def _tpoint_coverage_check(self, targets, now: datetime) -> None:
        """TPoint coverage check (scheduler/tpoint_coverage.py): the minutes
        each of tonight's target windows spends in TPoint cells with no or
        few samples on the side the mount will be on (west of the meridian
        after the flip). The record goes into plan["tpoint_coverage"]; a
        warning is a run event and (tpoint_coverage_arm_warn alert) one push
        per night. Reads TPoint's files only; never raises, never blocks."""
        try:
            from photonscript.scheduler import tpoint_coverage as tc
            mode = tc.arm_mode(self.config)
            if mode == "off":
                return
            cov = tc.current(self.config, refresh=True)
            rec = tc.window_check(self.config, cov, targets, now=now)
            self.plan["tpoint_coverage"] = {k: rec.get(k) for k in
                                            ("warn", "overall", "line", "targets")}
            night = self.plan.get("night_of")
            if not rec.get("warn"):
                logger.info("%s", rec.get("line"))
                return
            logger.warning("%s", rec.get("line"))
            if getattr(self, "_tpcov_night", None) == night:
                return
            self._tpcov_night = night
            try:
                from photonscript.shared.night_events import events_path
                from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
                append_jsonl(events_path(self.config, night_of(self.config, now)),
                             {"t": iso_z(now), "rig": "rc16", "src": "photonscript",
                              "kind": "tpoint_coverage", "value": "warn",
                              "detail": rec.get("line"), "overall": rec.get("overall"),
                              "targets": rec.get("targets")})
            except Exception as e:  # noqa: BLE001
                logger.warning("TPoint coverage event not logged: %s", e)
            if mode == "alert":
                self._tpcov_alert = rec.get("line")
        except Exception as e:  # noqa: BLE001
            logger.warning("TPoint coverage check skipped: %s", e)

    async def _send_tpcov_alert(self) -> None:
        msg, self._tpcov_alert = getattr(self, "_tpcov_alert", None), None
        if not msg:
            return
        try:
            await notify(self.config, msg, title="PhotonScript TPoint coverage", kind="info")
        except Exception as e:  # noqa: BLE001
            logger.warning("TPoint coverage push failed: %s", e)

    def _unguided_limits(self, targets, projects, now: datetime) -> None:
        """Learned unguided limits (scheduler/unguided_limits.py) on
        tonight's unguided targets; the record goes into the plan snapshot
        (plan["unguided_limits"]). Never raises: a failure plans as before."""
        try:
            from photonscript.scheduler import unguided_limits as ul
            rec = ul.apply_targets(self.config, targets, projects, now=now)
        except Exception as e:  # noqa: BLE001
            logger.warning("unguided limits skipped: %s", e)
            rec = None
        self.plan["unguided_limits"] = rec

    def _piggy_lengths(self, targets, projects) -> None:
        """Piggy core 2026-10-14 (scheduler/piggy_length.py): tonight's
        Piggy-600 length per RC16 target (the goal's "OSC" override, the
        core-check length in piggy_core_length apply, the applied unguided
        Piggy limit as a cap) into plan["piggy_length"]; the companion
        dispatch reads it. Never raises: a failure plans as before."""
        try:
            from photonscript.scheduler import piggy_length as pl
            pb = ((self.plan or {}).get("unguided_limits") or {}).get("piggyback") or {}
            cap = float(pb["to_s"]) if pb.get("applied") and pb.get("to_s") else None
            rec = pl.plan(self.config, targets, projects, cap_s=cap,
                          core=pl.core_lengths(self.config, targets, projects))
            line = pl.summary(rec)
            if line:
                logger.info("%s", line)
        except Exception as e:  # noqa: BLE001
            logger.warning("Piggy lengths skipped: %s", e)
            rec = None
        self.plan["piggy_length"] = rec

    def _piggy_length_kwargs(self, pcfg):
        """(pcfg, extra kwargs) for generate_piggyback_companion_json from
        plan["piggy_length"]: one changed length = pcfg with it as
        piggyback_exposure_s; several = osc_segments. Unchanged otherwise."""
        try:
            from photonscript.scheduler import piggy_length as pl
            kw = pl.companion_kwargs((self.plan or {}).get("piggy_length"))
            if "exp_s" in kw:
                return pcfg.model_copy(update={"piggyback_exposure_s": kw["exp_s"]}), {}
            if kw.get("segments"):
                return pcfg, {"osc_segments": kw["segments"]}
        except Exception as e:  # noqa: BLE001
            logger.warning("Piggy lengths not applied: %s", e)
        return pcfg, {}

    def _piggy_unguided_cfg(self, pcfg):
        """The Piggy-600 companion's config with the learned unguided limit
        as its sub length (unguided_auto_length apply only; the record from
        this dispatch's _unguided_limits)."""
        pb = ((self.plan or {}).get("unguided_limits") or {}).get("piggyback") or {}
        if not pb.get("applied") or not pb.get("to_s"):
            return pcfg
        try:
            return pcfg.model_copy(update={"piggyback_exposure_s": float(pb["to_s"])})
        except Exception as e:  # noqa: BLE001
            logger.warning("Piggy-600 unguided limit not applied: %s", e)
            return pcfg

    # -- PS-144 dusk focus-offset calibration ---------------------------------

    def _focus_calibration_target(self, now: datetime):
        """The PS-76 focus_calibration target to put first in tonight's
        sequence: AF in FOCUS_CAL_FILTERS, one round, on a rich field
        FOCUS_CAL_ALT_LO to _HI deg up at dusk (first listed field that fits,
        else the highest). Records the field in self._focus_cal_field.
        Never raises: a planning error means no calibration tonight."""
        try:
            from photonscript.scheduler.nina_sequence_json import FOCUS_CAL_PREFIX
            from photonscript.scheduler.tracking_test import altitude
            from photonscript.shared.models import NinaSequenceTarget
            dusk = datetime.fromisoformat(self.plan["dusk_utc"].rstrip("Z"))
            when = max(now, dusk)
            lat = float(getattr(self.config, "observatory_lat", 31.9))
            lon = float(getattr(self.config, "observatory_lon", -109.0))
            best = None
            for name, ra, dec in FOCUS_CAL_FIELDS:
                alt = altitude(ra, dec, when, lat, lon)
                if FOCUS_CAL_ALT_LO <= alt <= FOCUS_CAL_ALT_HI:
                    best = (name, ra, dec, alt)
                    break
                if best is None or alt > best[3]:
                    best = (name, ra, dec, alt)
            name, ra, dec, alt = best
            self._focus_cal_field = {"name": name, "ra_hours": ra,
                                     "dec_degrees": dec,
                                     "alt_deg": round(alt, 1),
                                     "for_utc": when.isoformat() + "Z"}
            logger.info("Focus calibration first tonight: %s (%.0f deg up at "
                        "%s)", name, alt, when)
            return NinaSequenceTarget(
                name=f"{FOCUS_CAL_PREFIX}{name}", ra_hours=ra,
                dec_degrees=dec, focus_calibration=True,
                focus_calibration_rounds=1,
                focus_calibration_filters=focus_cal_filters(getattr(
                    self.config, "focus_calibration_filters", "")))
        except Exception as e:  # noqa: BLE001 - never fail a dispatch over it
            logger.warning("focus calibration skipped: %s", e)
            self._focus_cal_field = None
            return None

    async def _consume_focus_calibration(self) -> None:
        """After a successful dispatch that carried the calibration: turn
        focus_calibration_tonight off (live and in .env, the System page's
        path), log an event and push a note. Never raises."""
        field = getattr(self, "_focus_cal_field", None)
        if not field:
            return
        self._focus_cal_field = None
        self.config.focus_calibration_tonight = False
        from photonscript.scheduler.nina_sequence_json import FOCUS_CAL_PREFIX
        # PS-152: remember it for the night (persisted), so no re-dispatch
        # carries it again; marked "done" once its container finished
        self.focus_cal = {"night": (self.plan or {}).get("night_of"),
                          "container": f"{FOCUS_CAL_PREFIX}{field['name']}",
                          "status": "dispatched", "field": field}
        self._persist()
        saved = True
        try:
            from photonscript.shared import envfile
            envfile.update_env(envfile.env_path(),
                               {"PS_FOCUS_CALIBRATION_TONIGHT": "false"})
        except Exception as e:  # noqa: BLE001
            saved = False
            logger.warning("focus_calibration_tonight not reset in .env: %s", e)
        msg = (f"Focus-offset calibration dispatched first tonight on "
               f"{field['name']} ({field['alt_deg']:.0f} deg up at dusk; AF in "
               f"{','.join(FOCUS_CAL_FILTERS)}, about 25-30 min), then the "
               f"targets. focus_calibration_tonight is now off"
               + ("" if saved else " (live only: the .env write failed)") + ".")
        try:
            from photonscript.shared.night_events import events_path
            from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
            now = datetime.utcnow()
            append_jsonl(events_path(self.config, night_of(self.config, now)),
                         {"t": iso_z(now), "rig": "rc16", "src": "photonscript",
                          "kind": "focus_calibration", "value": "dispatched",
                          "detail": msg, "field": field})
        except Exception as e:  # noqa: BLE001
            logger.warning("focus calibration event not logged: %s", e)
        logger.info(msg)
        try:
            await notify(self.config, msg, title="PhotonScript focus calibration", kind="info")
        except Exception as e:  # noqa: BLE001
            logger.warning("focus calibration note not sent: %s", e)

    def _focus_cal_tonight(self) -> dict | None:
        """PS-152: tonight's focus-calibration record (dispatched or done),
        or None when none was dispatched for this plan's night."""
        fc = getattr(self, "focus_cal", None)
        if (isinstance(fc, dict) and fc.get("night")
                and fc.get("night") == (self.plan or {}).get("night_of")):
            return fc
        return None

    def _note_focus_cal_progress(self, tree) -> bool:
        """PS-152: mark tonight's dispatched focus calibration "done" when
        NINA's sequence state shows its container FINISHED: log a
        focus_calibration "done" event and persist. True when it did."""
        fc = self._focus_cal_tonight()
        if not fc or fc.get("status") != "dispatched" or tree is None:
            return False
        want = _norm_item(fc.get("container"))
        if _nina_item_status(tree, want) != "FINISHED":
            return False
        now = datetime.utcnow()
        fc["status"] = "done"
        fc["done_utc"] = now.isoformat(timespec="seconds") + "Z"
        self._persist()
        try:
            from photonscript.shared.night_events import events_path
            from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
            append_jsonl(events_path(self.config, night_of(self.config, now)),
                         {"t": iso_z(now), "rig": "rc16", "src": "photonscript",
                          "kind": "focus_calibration", "value": "done",
                          "detail": f"{fc['container']} finished",
                          "field": fc.get("field")})
        except Exception as e:  # noqa: BLE001
            logger.warning("focus calibration done event not logged: %s", e)
        logger.info("Focus calibration finished tonight: %s", fc["container"])
        return True

    async def _check_focus_cal_before_redispatch(self) -> None:
        """PS-152: before a re-dispatch stops NINA, read its sequence state
        once so a finished calibration is recorded as done. Best-effort
        (the re-dispatch leaves the calibration out either way)."""
        fc = self._focus_cal_tonight()
        if not fc or fc.get("status") != "dispatched":
            return
        try:
            tree, err = await asyncio.wait_for(self._watch_read_state(), 15)
            if not err:
                self._note_focus_cal_progress(tree)
        except Exception as e:  # noqa: BLE001
            logger.debug("focus calibration state check skipped: %s", e)

    # -- PS-181 arm with a recipe -------------------------------------------

    def _recipe_tonight(self) -> dict | None:
        """The armed recipe when it belongs to this plan's night, else None."""
        r = getattr(self, "recipe", None)
        if (isinstance(r, dict) and r.get("night")
                and r.get("night") == (self.plan or {}).get("night_of")):
            return r
        return None

    def _recipe_event(self, value: str, detail: str, **extra) -> None:
        try:
            from photonscript.shared.night_events import events_path
            from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
            now = datetime.utcnow()
            r = self._recipe_tonight() or {}
            append_jsonl(events_path(self.config, night_of(self.config, now)),
                         {"t": iso_z(now), "rig": "rc16", "src": "photonscript",
                          "kind": "arm_recipe", "value": value,
                          "recipe": r.get("id"), "detail": detail, **extra})
        except Exception as e:  # noqa: BLE001
            logger.warning("arm recipe event not logged: %s", e)

    def _recipe_content(self, content: str, name: str, guided: bool,
                        dither: bool, now: datetime) -> str:
        """PS-181: tonight's linted sequence with the armed recipe's test
        spliced in (sideload builder, same lint), or `content` unchanged when
        no recipe is due. A recipe already dispatched (or fallen back) tonight
        is never built again: re-dispatches run the normal remainder. A build
        or lint failure marks it "fallback" and queues one page. Never raises."""
        self._recipe_pending = None
        r = self._recipe_tonight()
        if not r or r.get("status") != "armed":
            if r:
                logger.info("Arm recipe %s already %s tonight: not repeated",
                            r.get("id"), r.get("status"))
            return content
        try:
            dusk = datetime.fromisoformat(self.plan["dusk_utc"].rstrip("Z"))
            at = (dusk.isoformat(timespec="seconds") + "Z") if now < dusk else ""
        except Exception:  # noqa: BLE001
            at = ""
        why = None
        try:
            from photonscript.scheduler.routers.sideload import build_rc16_from
            built = build_rc16_from(json.loads(content), name, guided, dither,
                                    r["id"], (), at, r.get("opts") or {})
            if built["lint"].ok:
                self._recipe_pending = {
                    "sequence": built["name"],
                    "container": built.get("test_container"),
                    "field": {k: built["field"].get(k) for k in (
                        "name", "summary", "est_minutes", "points",
                        "for_utc", "ra_hours", "dec_degrees")
                        if built["field"].get(k) is not None}}
                logger.info("Arm recipe %s spliced into tonight: %s",
                            r["id"], built["name"])
                return json.dumps(built["seq"], indent=2)
            why = "lint failed: " + "; ".join(
                f"[{f.rule}] {f.detail}" for f in built["lint"].findings
                if f.level == "ERROR")
        except Exception as e:  # noqa: BLE001 - never fail a dispatch over it
            why = f"could not build: {type(e).__name__}: {e}"
        r["status"] = "fallback"
        r["detail"] = why[:500]
        self._persist()
        msg = (f"Armed recipe {r.get('label')} NOT run tonight ({why[:300]}). "
               f"Dispatching the normal plan instead.")
        self._recipe_alert = msg
        self._recipe_event("fallback", msg)
        logger.warning(msg)
        return content

    async def _send_recipe_alert(self) -> None:
        msg, self._recipe_alert = getattr(self, "_recipe_alert", None), None
        if msg:
            try:
                await notify(self.config, msg, title="PhotonScript arm recipe",
                             priority=1, kind="act")
            except Exception as e:  # noqa: BLE001
                logger.warning("arm recipe page not sent: %s", e)

    async def _consume_recipe(self) -> None:
        """After a successful start that carried the recipe: mark it
        dispatched (persisted, so no re-dispatch repeats it), log an event,
        push a note. Never raises."""
        built, self._recipe_pending = getattr(self, "_recipe_pending", None), None
        r = self._recipe_tonight()
        if not built or not r:
            return
        r.update({"status": "dispatched", "container": built.get("container"),
                  "sequence": built.get("sequence"), "field": built.get("field"),
                  "dispatched_utc": datetime.utcnow().isoformat(
                      timespec="seconds") + "Z"})
        self._persist()
        f = built.get("field") or {}
        msg = (f"Arm recipe {r.get('label')} dispatched and started: "
               f"{built.get('container') or '?'} runs once before tonight's "
               f"targets" + (f" ({f['summary']})" if f.get("summary") else
                             (f" (~{f['est_minutes']} min)"
                              if f.get("est_minutes") else "")) + ".")
        self._recipe_event("dispatched", msg, sequence=built.get("sequence"),
                           container=built.get("container"))
        logger.info(msg)
        try:
            await notify(self.config, msg, title="PhotonScript arm recipe", kind="info")
        except Exception as e:  # noqa: BLE001
            logger.warning("arm recipe note not sent: %s", e)

    def _note_recipe_progress(self, tree) -> bool:
        """Mark tonight's dispatched (or started) recipe "done" once NINA
        shows its test container FINISHED (event + persist). True when it
        did."""
        r = self._recipe_tonight()
        if (not r or r.get("status") not in ("dispatched", "started")
                or tree is None):
            return False
        if _nina_item_status(tree, _norm_item(r.get("container"))) != "FINISHED":
            return False
        r["status"] = "done"
        r["done_utc"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
        self._persist()
        self._recipe_event("done", f"{r.get('container')} finished")
        logger.info("Arm recipe finished tonight: %s", r.get("container"))
        return True

    def _reconcile_recipe(self, tree) -> str:
        """PS-183: classify a dispatched recipe from NINA's sequence state
        before a re-dispatch rebuilds the sequence. Container FINISHED:
        "done". Container RUNNING, anything inside it RUNNING / FINISHED, or
        any TPoint point container FINISHED: "started" (it ran at least
        partly; a re-dispatch does not repeat it). Otherwise (CREATED, or
        absent because NINA restarted or holds another sequence): back to
        "armed" so this re-dispatch includes it again. Returns the status it left. tree is never None here."""
        r = self._recipe_tonight()
        st = r.get("status")
        if self._note_recipe_progress(tree):
            return "done"
        from photonscript.scheduler.nina_sequence_json import TPOINT_POINT_PREFIX
        want = _norm_item(r.get("container"))
        cont = _nina_item_status(tree, want)
        ran = _nina_recipe_ran(tree, want, _norm_item(TPOINT_POINT_PREFIX))
        if cont == "RUNNING" or ran:
            if st != "started":
                r["status"] = "started"
                r["started_utc"] = datetime.utcnow().isoformat(
                    timespec="seconds") + "Z"
                self._persist()
                self._recipe_event(
                    "started", f"{r.get('container')} "
                    + ("running" if cont == "RUNNING" else "partly run")
                    + " at a re-dispatch: not repeated")
            return "started"
        if st == "started":
            return "started"   # it ran before; never re-run a partial test
        why = (f"{r.get('container')} {cont}" if cont
               else f"{r.get('container')} not in NINA's sequence")
        r["status"] = "armed"
        r["redispatches"] = int(r.get("redispatches") or 0) + 1
        r["detail"] = f"re-included at a re-dispatch: {why} (never started)"
        self._persist()
        self._recipe_event("re-included", r["detail"])
        logger.info("Arm recipe %s re-included: %s", r.get("id"), why)
        return "armed"

    async def _check_recipe_before_redispatch(self) -> None:
        """PS-183: before a re-dispatch rebuilds tonight's sequence, read
        NINA's state once and reconcile the dispatched recipe (done /
        started / re-included, _reconcile_recipe). When NINA cannot be read
        the recipe stays out (as PS-181): an unknown state never repeats a
        test that may have run."""
        r = self._recipe_tonight()
        if not r or r.get("status") not in ("dispatched", "started"):
            return
        try:
            tree, err = await asyncio.wait_for(self._watch_read_state(), 15)
        except Exception as e:  # noqa: BLE001
            tree, err = None, f"{type(e).__name__}: {e}"
        if err or tree is None:
            logger.warning("arm recipe state not read before re-dispatch "
                           "(%s): left out", err)
            return
        try:
            self._reconcile_recipe(tree)
        except Exception as e:  # noqa: BLE001 - never fail a dispatch over it
            logger.warning("arm recipe reconcile failed: %s", e)

    def _calibration_slot(self, targets, now: datetime) -> dict | None:
        """PS-93: the PHD2 calibration field when tonight needs a calibration
        (phd2_calibration.needs_calibration, or a mid-night invalidation in
        _cal_force), else None and the sequence is exactly as before. Saves
        the plan (field, hold) the RC16 agent grades and retries against, and
        consumes a pending manual request. Never raises: a planning error
        means no slot."""
        try:
            from photonscript.scheduler import phd2_calibration as pc
            from photonscript.scheduler.tracking_test import hour_angle
            forced = getattr(self, "_cal_force", None)
            request = pc.pending_request(self.config)
            need = ({"needed": True, "reason": forced} if forced else
                    pc.needs_calibration(pc.load_active(self.config),
                                         pc.load_live(self.config), self.config,
                                         now, request))
            if not need["needed"]:
                logger.info("PHD2 calibration slot: not needed (%s)", need["reason"])
                pc.save_plan(self.config, None)
                return None
            dusk = datetime.fromisoformat(self.plan["dusk_utc"].rstrip("Z"))
            # the slot runs after the twilight AF (about 20 min before astro
            # dusk) or, on a late arm / re-dispatch, a few minutes from now
            when = max(now + timedelta(minutes=5), dusk - timedelta(minutes=20))
            first = targets[0] if targets else None
            ha = (hour_angle(first.ra_hours, max(now, dusk),
                             float(getattr(self.config, "observatory_lon", -109.0)))
                  if first is not None else None)
            field = pc.pick_calibration_field(self.config, when, ha)
            hold = int(getattr(self.config, "phd2_cal_hold_s", 240) or 240)
            pc.save_plan(self.config, {
                "night": self.plan.get("night_of"), "created_utc": f"{now:%Y-%m-%dT%H:%M:%S}Z",
                "reason": need["reason"], "field": field, "hold_s": hold,
                "status": "pending", "attempts": 0, "forced": bool(forced)})
            if request:
                pc.clear_request(self.config)
            logger.info("PHD2 calibration slot: %s at %s (%s)", field.get("name"),
                        field.get("for_utc"), need["reason"])
            return field
        except Exception as e:  # noqa: BLE001 - never fail a dispatch over it
            logger.warning("PHD2 calibration slot skipped: %s", e)
            return None

    async def recalibrate(self, reason: str) -> bool:
        """PS-93 option C, the mid-night fallback: the calibration became
        invalid (guide binning / profile changed, PHD2 uncalibrated, or a
        manual 'now'). Stop the sequence and the guider, then re-dispatch the
        remainder with a PHD2_CALIBRATION slot (companion untouched). Once per
        night, RUNNING only, and only with at least 1 h of dark left (each
        costs 5 to 10 min and repeats the start area)."""
        from photonscript.scheduler import phd2_calibration as pc
        night = self.plan.get("night_of")
        if self.state != "RUNNING" or not night or self._recal_night == night:
            return False
        if pc.cfg_mode(self.config) == "never":
            return False
        if not self._use_guiding():
            # PS-66: an unguided night has no PHD2 calibration to fix; a
            # re-dispatch would only cost 5 to 10 min of dark
            logger.info("recalibration (%s) skipped: night is unguided", reason)
            return False
        now = datetime.utcnow()
        left_h = (self._dawn() - now).total_seconds() / 3600.0
        if left_h < 1.0:
            logger.info("recalibration (%s) skipped: %.1f h of dark left", reason, left_h)
            return False
        self._recal_night = night
        self._persist()
        steps = []
        for label, key in (("stop", "sequence_stop"), ("guider stop", "guider_stop")):
            ok = await self._nina(key) is not None
            steps.append(f"{label} {'ok' if ok else 'FAILED'}")
        self._cal_force = reason
        try:
            ok = await self._dispatch_and_start(companion=False, fail_state=None)
        finally:
            self._cal_force = None
        steps.append(f"re-dispatch {'ok' if ok else 'FAILED'}")
        report = "; ".join(steps)
        self._set_state("RUNNING", f"PHD2 recalibration ({reason}): {report}")
        logger.warning("PHD2 recalibration re-dispatch (%s): %s", reason, report)
        await notify(self.config,
                     f"PHD2 calibration invalid ({reason}): the remainder is "
                     f"re-dispatched with a calibration slot first ({report}).",
                     title="PhotonScript PHD2 calibration", priority=1, kind="info")
        return ok

    async def dispatch_raw(self, seq: dict, label: str) -> bool:
        """Load + start an arbitrary sequence (calibration). Refused while a
        night is active, or watched (PS-136). Between the load and the start
        it reads NINA's own validation (PS-132 nina_validation): problems are
        pushed; nina_load_validation=refuse also skips the start when a
        validator threw."""
        if self.state in ("RUNNING", "PAUSED_UNSAFE", WATCH_STATE, PAUSE_STATE):
            self.detail = f"armer is {self.state}: not interrupting"
            return False
        # PS-113: never stop a calibration capture job's sequence on NINA #1
        from photonscript.scheduler.calibration_capture import busy as _cal_busy
        if _cal_busy("rc16"):
            self.detail = "a calibration capture job is running on the RC16"
            return False
        await self._nina("sequence_stop")
        t0 = datetime.now()   # local, like NINA's log lines
        loaded = await self._nina("sequence_load", method="POST",
                                  json_body=seq)
        if loaded is not None:
            refused = await self._validate_load(t0, label)
            if refused:
                self.detail = refused
                logger.warning("dispatch_raw %s: %s", label, refused)
                return False
        started = await self._nina("sequence_start", skipValidation="true")
        ok = loaded is not None and started is not None
        if ok:
            self.last_raw = {"label": label,
                             "at": datetime.utcnow().isoformat() + "Z"}
        logger.info("dispatch_raw %s: %s", label, "started" if ok
                    else f"FAILED ({self.detail})")
        return ok

    async def _validate_load(self, since: datetime, label: str) -> str | None:
        """PS-132 load validation for the RC16 dispatch_raw (same module and
        config as nina_dispatch: nina_load_validation alert | refuse | off).
        Pushes once on a problem. Returns the refusal text when refuse mode
        and a validator threw, else None. Never raises."""
        try:
            from photonscript.scheduler import nina_validation as nv
            from photonscript.shared.rigs import RC16
            vmode = nv.mode(self.config)
            if vmode == "off":
                return None
            res = await nv.check_loaded(self.config.nina_base_url, self.config,
                                        RC16, since=since)
            self.last_validation = res
            if res["ok"]:
                return None
            await nv.alert(self.config, RC16, res, f"armer dispatch: {label}")
            if vmode == "refuse" and res.get("errors"):
                return ("loaded but NOT started (NINA validation: "
                        + str(res.get("detail")) + ")")
        except Exception as e:  # noqa: BLE001 - never fail a dispatch over it
            logger.warning("load validation (%s) failed: %s", label, e)
        return None

    async def _dispatch_and_start(self, companion: bool = True,
                                  fail_state: str | None = "ERROR") -> bool:
        """companion=False skips the NINA #2 companion (a mid-night re-dispatch
        must not restart the Piggy-600's running sequence). fail_state=None
        leaves the armer state alone on failure (the caller handles it).
        2026-11-05: dispatch_started_at / dispatch_ended_at mark a (re-)
        dispatch in flight (NINA #1 stopped on purpose), so the NINA
        watchdog's idle-while-armed check never counts it."""
        self.dispatch_started_at = datetime.utcnow()
        self.dispatch_ended_at = None
        try:
            return await self._dispatch_and_start_body(companion, fail_state)
        finally:
            self.dispatch_ended_at = datetime.utcnow()

    def dispatch_in_flight(self) -> bool:
        """True while a (re-)dispatch stops, loads or starts NINA #1."""
        return (getattr(self, "dispatch_started_at", None) is not None
                and getattr(self, "dispatch_ended_at", None) is None)

    async def _dispatch_and_start_body(self, companion: bool,
                                       fail_state: str | None) -> bool:
        # PS-183: reconcile a dispatched recipe with NINA's state BEFORE the
        # sequence is rebuilt, so one that never started is included again
        await self._check_recipe_before_redispatch()
        # PS-326: two NINAs on one focuser ruin each other's subs
        shared = await self._focuser_shared_check("dispatch")
        if shared and shared["enforced"]:
            self.detail = (f"Focuser check blocked the night: {shared['line']}; "
                           f"NINA #1 not loaded. Fix: {shared['fix']}")
        elif await self._mount_link_held():     # PS-322: no mount, no night
            return False
        if (shared and shared["enforced"]) or not self._dispatch():
            await self._send_recipe_alert()   # PS-181
            if fail_state:
                self._set_state(fail_state)
            await notify(self.config, f"Dispatch FAILED: {self.detail}",
                         title="PhotonScript ERROR", priority=1, kind="act", safety=True)
            return False
        await self._send_recipe_alert()   # PS-181: fallback page, once
        await self._send_gate_alert()     # PS-197: split fallback page
        await self._send_tpcov_alert()    # TPoint coverage, once a night
        # PS-152: note a finished dusk calibration before the stop clears it
        await self._check_focus_cal_before_redispatch()
        # Per ninaAPI spec: POST /sequence/load with the sequence JSON as the
        # request body; load 400s if a sequence is running, so stop first
        # and wait until NINA #1 has actually wound down (2026-10-13: the
        # restart's load and start ran 1 s before SEQUENCE-FINISHED).
        self._dispatch_step("waiting for NINA #1 to stop")
        await self._nina("sequence_stop")  # harmless if nothing running
        await self._wait_nina1_stopped()
        # 2026-10-13: before every (re-)dispatch of an unguided night, no
        # PHD2 guider connected in NINA #1
        await self._unguided_guard("dispatch")
        content = json.loads(self.sequence_path.read_text(encoding="utf-8"))
        loaded = started = None
        for attempt in range(len(DISPATCH_BUSY_BACKOFF_S) + 1):
            self._dispatch_step("loading and starting the sequence"
                                + (f" (retry {attempt})" if attempt else ""))
            loaded = await self._nina("sequence_load", method="POST",
                                      json_body=content)
            # skipValidation: our sequence connects equipment in its start
            # area, so pre-start validation ('camera not connected') is
            # expected noise. Never start after a failed load: that would
            # start whatever NINA still has loaded.
            started = (await self._nina("sequence_start", skipValidation="true")
                       if loaded is not None else None)
            if loaded is not None and started is not None:
                break
            if attempt >= len(DISPATCH_BUSY_BACKOFF_S) or                     not _sequence_busy(self.detail):
                break
            wait = DISPATCH_BUSY_BACKOFF_S[attempt]
            logger.warning("dispatch: NINA #1 %s; stop and retry %d/%d in "
                           "%.0f s", self.detail, attempt + 1,
                           len(DISPATCH_BUSY_BACKOFF_S), wait)
            await _armer_sleep(wait)
            await self._nina("sequence_stop")
            await self._wait_nina1_stopped(max_wait_s=DISPATCH_BUSY_RETRY_WAIT_S)
        if loaded is None or started is None:
            if fail_state:
                self._set_state(fail_state, f"ninaAPI load/start failed "
                                f"({self.detail})")
            await notify(self.config, f"Dispatch failed: {self.detail}",
                         title="PhotonScript ERROR", priority=1, kind="act", safety=True)
            return False
        # One arm covers both scopes: fire a calibration companion at NINA #2.
        # Best-effort — a piggyback problem never fails the RC16 night.
        await self._consume_focus_calibration()   # PS-144: one-shot reset
        await self._consume_recipe()              # PS-181: one-shot
        if companion:
            await self._dispatch_piggyback_companion()
        await self._send_block_alerts()   # PS-85: history decisions, once per target
        # PS-197: what NINA #1 actually holds now (a load that kept an older
        # sequence would still guide on an unguided night)
        await self._unguided_guard("loaded")
        self._ledger("dispatch")
        return True

    def _dispatch_step(self, step: str) -> None:
        """Progress of a background Resume / Restart re-dispatch for the
        dashboard: pause_info["resume" | "restart"]["step"]."""
        p = getattr(self, "pause_info", None)
        if not isinstance(p, dict) or p.get("phase") != "resuming":
            return
        for k in ("resume", "restart"):
            if isinstance(p.get(k), dict):
                p[k]["step"] = step

    async def _nina1_running(self) -> list[str] | None:
        """Names of NINA #1's RUNNING sequence items ([] = idle, also when
        nothing is loaded), None when the state cannot be read. Leaves
        self.detail as it was (a read is not a dispatch error)."""
        from photonscript.scheduler.sideload import nina_running
        keep = self.detail
        try:
            data = await self._nina("sequence_state")
        except Exception:  # noqa: BLE001
            data = None
        if data is None:
            err = str(self.detail or "").lower()
            self.detail = keep
            if "no sequence" in err or "not loaded" in err:
                return []
            return None
        self.detail = keep
        return nina_running(data)

    async def _wait_nina1_stopped(self, max_wait_s: float = STOP_IDLE_MAX_WAIT_S,
                                  poll_s: float = STOP_IDLE_POLL_S) -> bool | None:
        """After a sequence stop: poll until NINA #1's sequence reads not
        running (True), re-sending the stop every STOP_RESEND_S. False when
        it still runs at max_wait_s, None when the state stays unreadable
        (the caller goes on: the load/start retry is the backstop). Bounded
        by poll count, so a slow NINA never wedges the armer."""
        polls = max(1, int(max_wait_s / poll_s))
        resend = max(1, int(STOP_RESEND_S / poll_s))
        misses = 0
        running: list[str] = []
        for i in range(polls + 1):
            running = await self._nina1_running()
            if running is None:
                misses += 1
                if misses >= STOP_UNREADABLE_POLLS:
                    logger.warning("dispatch: NINA #1 sequence state unreadable "
                                   "after the stop; going on")
                    return None
            elif not running:
                if i:
                    logger.info("dispatch: NINA #1 stopped after %.0f s",
                                i * poll_s)
                return True
            else:
                misses = 0
                self._dispatch_step(f"waiting for NINA #1 to stop ({i * poll_s:.0f} s, "
                                    f"{(running or ['running'])[0]})")
            if i >= polls:
                break
            await _armer_sleep(poll_s)
            if running and (i + 1) % resend == 0:
                await self._nina("sequence_stop")
        logger.warning("dispatch: NINA #1 still running %s %.0f s after the "
                       "stop", ", ".join((running or [])[:3]), max_wait_s)
        return False

    def _record_companion(self, state: str, detail: str = "",
                          sequence: str | None = None,
                          reason: str = "arm") -> dict:
        """PS-15: store the companion dispatch outcome (status() / the Arm
        card), persist it and write one kind "companion_dispatch" line in
        runs/<night>_events.jsonl. Returns the record. Never raises."""
        now = datetime.utcnow()
        rec = {"night": (getattr(self, "plan", None) or {}).get("night_of"),
               "at": _iso(now), "state": state, "detail": detail,
               "sequence": sequence, "reason": reason}
        self.companion = rec
        try:
            self._persist()
        except Exception:  # noqa: BLE001
            pass
        try:
            from photonscript.shared.night_events import events_path
            from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
            append_jsonl(events_path(self.config, night_of(self.config, now)),
                         {"t": iso_z(now), "rig": "piggyback",
                          "src": "photonscript", "kind": "companion_dispatch",
                          "value": state, "detail": detail,
                          "sequence": sequence, "reason": reason})
        except Exception as e:  # noqa: BLE001
            logger.warning("companion dispatch event (%s) not logged: %s",
                           state, e)
        return rec

    async def _dispatch_piggyback_companion(self, reason: str = "arm") -> dict:
        """Dispatch the piggyback calibration companion to NINA #2 alongside the
        RC16 night, so a single arm covers both scopes' calibration. OSC dawn
        flats always; roof-closed OSC darks/bias only when NINA #2 can see the
        shared safety monitor. Never raises — logged + noted, never fatal.
        PS-15: returns the outcome record (also kept in self.companion):
        state dispatched | lint_refused | failed | error | skipped."""
        cfg = self.config
        if not getattr(cfg, "piggyback_enabled", False):
            return self._record_companion("skipped", "piggyback off",
                                          reason=reason)
        if not getattr(cfg, "piggyback_calibrate_on_arm", True):
            return self._record_companion(
                "skipped", "piggyback_calibrate_on_arm off", reason=reason)
        # PS-326: also here, for a companion sent again on its own mid-night
        shared = await self._focuser_shared_check("companion")
        if shared and shared["enforced"]:
            await notify(cfg, "Piggyback companion NOT started: "
                         f"{shared['line']}. Fix: {shared['fix']}.",
                         title="PhotonScript piggyback", priority=1, kind="act")
            return self._record_companion("failed", shared["line"], reason=reason)
        path = None
        try:
            from photonscript.shared.rigs import (rig_config, nina_dispatch,
                                                  PIGGYBACK)
            from photonscript.scheduler.calibration import (
                generate_piggyback_companion_json)
            pcfg = rig_config(cfg, PIGGYBACK)
            # Auto-detect whether NINA #2 can see the shared safety monitor:
            # actively connect it, then read state. If it's in the NINA #2
            # profile it comes up and the companion gates roof-closed darks/bias
            # on it; if not, the companion is dawn-flats-only. No manual flag.
            from photonscript.scheduler.preflight import _ensure_connected
            # The Alpaca safety-monitor connect on NINA #2 is flaky — a single
            # miss dropped the OSC to flats-only (and left it with no darks/bias).
            # Retry once before giving up.
            has_safety = False
            for _attempt in range(2):
                try:
                    has_safety, _sm_payload, _sm_err = await _ensure_connected(
                        pcfg, "safetymonitor")
                except Exception:  # noqa: BLE001
                    has_safety = False
                if has_safety:
                    break
                await asyncio.sleep(3)
            # PS-189: connect the Wanderer Cover's flat device before the
            # companion (its Start area connects it too); best effort
            from photonscript.shared.rigs import cover_enabled
            if cover_enabled(cfg):
                try:
                    ok_fd, _p, err_fd = await _ensure_connected(pcfg, "flatdevice",
                                                                attempts=2)
                    if not ok_fd:
                        logger.warning("Piggy-600 flat device not connected: %s",
                                       err_fd)
                except Exception as e:  # noqa: BLE001
                    logger.warning("Piggy-600 flat device connect: %s", e)
            # Shoot OSC lights while the roof is open, but only when NINA #2 can
            # see the shared safety monitor (has_safety) — lights must be roof-gated.
            want_lights = bool(getattr(cfg, "piggyback_image_lights", True)
                               and has_safety)
            pcfg = self._piggy_unguided_cfg(pcfg)
            pcfg, seg_kw = self._piggy_length_kwargs(pcfg)
            # 2026-10-21 flats_when=both: no OSC dawn set when this
            # evening's dusk flats already shot one (2026-10-24: counted
            # frames, calibration.osc_dawn_wanted)
            from photonscript.scheduler.calibration import osc_dawn_wanted
            try:
                osc_dawn = osc_dawn_wanted(cfg)
            except Exception:  # noqa: BLE001 - keep the dawn set
                osc_dawn = True
            seq_text = generate_piggyback_companion_json(
                pcfg, has_safety=has_safety, with_lights=want_lights,
                **({} if osc_dawn else {"dawn_flats": False}), **seg_kw)
            seq_dir = self.sequence_path.parent
            seq_dir.mkdir(exist_ok=True)
            path = seq_dir / f"piggyback_companion_{datetime.now():%Y%m%d_%H%M}.json"
            path.write_text(seq_text, encoding="utf-8")
            # PS-132: the companion's own lint gates the dispatch (no mount
            # moves, cold setpoint, guarded light loops, and flats NINA #2
            # can validate without a filter wheel). A sequence NINA cannot
            # validate does nothing anyway; say so instead of starting it.
            from photonscript.scheduler.sideload import lint_companion
            from photonscript.scheduler.sequence_lint import format_result
            lint_res = lint_companion(json.loads(seq_text))
            if not lint_res.ok:
                errs = "; ".join(f"[{f.rule}] {f.detail}"
                                 for f in lint_res.findings
                                 if f.level == "ERROR")
                logger.warning("Piggyback companion NOT dispatched, lint "
                               "failed: %s", format_result(lint_res))
                await notify(cfg, "Piggyback companion NOT started: its lint "
                             f"failed ({errs[:400]}). RC16 night is "
                             "unaffected.", title="PhotonScript piggyback",
                             priority=1, kind="act")
                return self._record_companion("lint_refused", errs[:400],
                                              path.name, reason)
            res = await nina_dispatch(pcfg.nina_base_url, json.loads(seq_text),
                                      config=cfg, rig=PIGGYBACK)
            if res.get("ok"):
                mode = ("lights+flats+darks/bias" if want_lights else
                        ("flats+darks/bias" if has_safety else "flats only"))
                logger.info("Piggyback companion dispatched to NINA #2 (%s)",
                            mode)
                rec = self._record_companion("dispatched", mode, path.name,
                                             reason)
                if has_safety:
                    await notify(cfg, "Piggyback companion started on NINA #2 — "
                                 "sees the roof: dawn flats + roof-closed darks/bias"
                                 + (" + OSC lights" if want_lights else ""),
                                 title="PhotonScript piggyback", kind="info")
                else:
                    # Darks/bias now run UNCONDITIONALLY (time-capped at dusk)
                    # when NINA #2 can't see the safety monitor — the OSC would
                    # otherwise have zero matching calibration. Flag it so the
                    # (slightly-riskier) mode is visible, and name the real fix.
                    await notify(cfg, "OSC darks/bias running UNCONDITIONALLY "
                                 "tonight — NINA #2 can't see the safety monitor, "
                                 "so they're time-capped at dusk instead of "
                                 "roof-gated (a few frames may be junked if the "
                                 "roof opens early). Add the safety monitor to the "
                                 "NINA #2 profile to roof-gate them.",
                                 title="PhotonScript piggyback", priority=1, kind="info")
                return rec
            logger.warning("Piggyback companion dispatch failed: %s",
                           res.get("detail"))
            rec = self._record_companion("failed", str(res.get("detail") or ""),
                                         path.name, reason)
            await notify(cfg, "Piggyback calibration companion did NOT start "
                         f"(NINA #2: {res.get('detail')}). RC16 night is "
                         "unaffected.", title="PhotonScript piggyback",
                         priority=1, kind="act")
            return rec
        except Exception as e:  # noqa: BLE001
            logger.warning("Piggyback companion dispatch error: %s", e)
            return self._record_companion("error", str(e)[:400],
                                          path.name if path else None, reason)

    # -- PS-136: watch a sideloaded night ---------------------------------------
    #
    # 2026-10-05: both NINAs ran hand-sideloaded sequences (PS-123) with the
    # armer DISARMED, so nothing checked the dawn shutdown, guiding, unsafe
    # pauses or refused a deploy. WATCHING tracks such a night without ever
    # loading, starting, stopping or re-dispatching a sequence (the only
    # commands it can send: the guiding watchdog's one PHD2 restart, as on an
    # armed night, and watch_dawn_action="shutdown" if chosen).

    def _watch_event(self, value: str, detail: str = "",
                     now: datetime | None = None, **extra) -> None:
        """One kind "watch" line in runs/<night>_events.jsonl. Never raises."""
        try:
            from photonscript.shared.night_events import events_path
            from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
            now = now or datetime.utcnow()
            append_jsonl(events_path(self.config, night_of(self.config, now)),
                         {"t": iso_z(now), "rig": "rc16", "src": "photonscript",
                          "kind": "watch", "value": value, "detail": detail,
                          **extra})
        except Exception as e:  # noqa: BLE001
            logger.warning("watch event (%s) not logged: %s", value, e)

    async def _watch_read_state(self):
        """(tree, error) of NINA #1's sequence state (sideload helper)."""
        from photonscript.scheduler.sideload import read_sequence_state
        return await read_sequence_state(self.config.nina_base_url)

    async def start_watch(self, trigger: str = "button", sideload: dict | None = None,
                    now: datetime | None = None) -> dict:
        """Start WATCHING tonight's sideloaded night. trigger "auto" (the
        detector saw NINA #1 run tonight's RC16 sideload) or "button".
        Refused unless the armer is DISARMED / COMPLETE / ERROR, or once
        tonight's dawn shutdown time has passed. Sends nothing to NINA.
        Returns {"ok", "detail", **status}."""
        now = now or datetime.utcnow()
        if self.state not in WATCH_FROM_STATES:
            return {**self.status(), "ok": False,
                    "detail": f"armer is {self.state}: watch only from "
                              "DISARMED, COMPLETE or ERROR"}
        plan = watch_plan(self.config, now)
        if "error" in plan:
            return {**self.status(), "ok": False, "detail": plan["error"]}
        try:
            due = self._shutdown_due_at(plan)
        except Exception:  # noqa: BLE001
            due = datetime.fromisoformat(plan["dawn_utc"].rstrip("Z")) + timedelta(minutes=30)
        if now >= due:
            return {**self.status(), "ok": False,
                    "detail": f"tonight's dawn shutdown time ({due:%H:%M}Z) "
                              "has passed: nothing to watch"}
        if sideload is None:
            from photonscript.scheduler.auto_armer import sideload_tonight
            sideload = sideload_tonight(self.config, now, rig="rc16")
        sl = dict(sideload or {})
        gt = guided_targets_from_file(sl.get("file"))
        self.plan = plan
        self.sequence_path = Path(sl["file"]) if sl.get("file") else None
        self.guiding_override = (None if gt is None
                                 else ("guided" if gt else "unguided"))
        self._guiding_alerted = False
        self._not_locked_ticks = 0
        self._not_locked_since = None
        self._guiding_recovered = self._guiding_escalated = False
        self._guiding_gate = GuidingAlertGate(self.config)
        self._unsafe_since = self._safe_since = None
        self._unsafe_check_done = False
        self.shutdown = None
        self.last_raw = None
        name = sl.get("value") or "a hand-loaded sequence"
        self.watch = {"since": now.replace(microsecond=0).isoformat() + "Z",
                      "trigger": trigger, "sequence": name,
                      "sideload": ({k: sl.get(k) for k in ("t", "value", "file", "recipe")}
                                   if sl else None),
                      "guided_targets": gt, "paused": False, "pauses": 0,
                      "idle_ticks": 0, "running": [],
                      "shutdown_due_utc": due.isoformat() + "Z"}
        detail = (f"Watching sideloaded night: {name} ({trigger}); dawn check "
                  f"at {due:%H:%M}Z. No dispatch.")
        self._set_state(WATCH_STATE, detail)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        self._watch_event("start", detail, now, trigger=trigger, sequence=name,
                          guided_targets=gt)
        self._start_nina2_mount_check("watch")   # PS-139
        guide_txt = ("guiding watchdog on " + ", ".join(gt) if gt else
                     "no guided targets: guiding watchdog off" if gt is not None
                     else "guiding per config (sequence file not read)")
        await notify(self.config,
                     f"WATCHING the sideloaded night ({name}, {trigger}). "
                     f"PhotonScript sends no sequence; it alerts on unsafe "
                     f"pauses and guiding ({guide_txt}), refuses updates, and "
                     f"checks park + coolers at {due:%H:%M}Z.",
                     title="PhotonScript watching", kind="info")
        return {**self.status(), "ok": True, "detail": detail}

    async def maybe_adopt(self, now: datetime | None = None,
                          reader=None) -> dict | None:
        """The auto path: armer idle, tonight has a successful RC16 sideload
        (not one stopped by hand), and NINA #1 runs something. Returns the
        start_watch() result, or None when nothing to adopt. Never raises."""
        try:
            if (not getattr(self.config, "watch_sideload_auto", True)
                    or self.state not in WATCH_FROM_STATES):
                return None
            from photonscript.scheduler.auto_armer import sideload_tonight
            from photonscript.scheduler.sideload import nina_running
            now = now or datetime.utcnow()
            sl = sideload_tonight(self.config, now, rig="rc16")
            if not sl or (self._watch_declined
                          and str(sl.get("t")) == self._watch_declined):
                return None
            if reader is None:
                tree, err = await self._watch_read_state()
            else:
                tree, err = await reader(self.config.nina_base_url)
            if err or not nina_running(tree):
                return None
            res = await self.start_watch("auto", sideload=sl, now=now)
            return res if res.get("ok") else None
        except Exception as e:  # noqa: BLE001
            logger.warning("watch auto-adopt check failed: %s", e)
            return None

    def _watch_guiding_active(self, running: list[str]) -> bool:
        """Run the guiding watchdog this tick? Only while a target that has
        a StartGuiding in the sideloaded file is RUNNING (so the unguided
        tracking test and unsafe waits never trip it). Without the file:
        config guided_default, and never during a tracking test, an optics
        test or a focus calibration (PS-152: is_test_target)."""
        names = {_norm_item(n) for n in running}
        gt = (self.watch or {}).get("guided_targets")
        if gt is None:
            from photonscript.shared.target_names import is_test_target
            return (bool(getattr(self.config, "guided_default", True))
                    and bool(names)
                    and not any(is_test_target(n) for n in names))
        return any(_norm_item(t) in names for t in gt)

    async def _watch_tick(self, now: datetime) -> None:
        w = self.watch if isinstance(self.watch, dict) else {}
        self.watch = w
        if now >= self._shutdown_due_at():
            await self._watch_end("dawn", now)
            return
        tree, err = await self._watch_read_state()
        if err is None:
            from photonscript.scheduler.sideload import nina_running
            running = nina_running(tree)
            w["running"] = running[-3:]
            if running:
                w["idle_ticks"] = 0
            else:
                w["idle_ticks"] = int(w.get("idle_ticks") or 0) + 1
                if w["idle_ticks"] >= WATCH_END_IDLE_TICKS:
                    await self._watch_end("sequence ended", now)
                    return
        else:
            running = []   # unreadable: never ends the watch, never alarms
        safe = await self._is_safe()
        self._record_safety(safe, now)
        eff = await self._effective_safe(safe, now)   # dropout grace
        await self._watch_safety_monitor(now, safe)
        await self._story("roof", now, safe)   # PS-212
        if eff is False:
            if not w.get("paused"):
                w["paused"] = True
                w["pauses"] = int(w.get("pauses") or 0) + 1
                self._unsafe_since = now
                self._unsafe_check_done = False
                if safe is False:
                    await self._crosscheck_unsafe(now)   # PS-1, observe only
                msg = (f"Watching: unsafe at {now:%H:%M}Z. The sideloaded "
                       "sequence should stop imaging, park and wait for safe "
                       "by itself; PhotonScript will not stop or restart it.")
                self._set_state(WATCH_STATE, msg)
                self._watch_event("pause", msg, now)
                await notify(self.config, "PAUSED (watching): unsafe. The "
                             "sideloaded sequence's own safety branch should "
                             "park and wait; the armer alerts if it keeps "
                             "imaging.", title="PhotonScript watching",
                             priority=1, kind="info")
            else:
                await self._watch_stuck_imaging(now, tree)
            return
        if safe is True and w.get("paused"):
            mins = (int((now - self._unsafe_since).total_seconds() // 60)
                    if self._unsafe_since else 0)
            w["paused"] = False
            self._unsafe_since = None
            msg = f"Watching: safe again after {mins} min; sequence resuming"
            self._set_state(WATCH_STATE, msg)
            self._watch_event("resume", msg, now)
            left = (self._dawn() - now).total_seconds() / 3600
            await notify(self.config, f"RESUMED (watching): safe again, "
                         f"{max(0.0, left):.1f} h of dark left. The sideloaded "
                         "sequence re-enters its targets by itself.",
                         title="PhotonScript watching", kind="info")
        # PS-64: an operator pause of a watched night mutes the guiding
        # watchdog only (alert-only: no NINA command is ever sent)
        if (running and self._watch_guiding_active(running)
                and not w.get("operator_paused")):
            await self._maybe_warn_not_guiding(now)
        self._persist()

    async def _watch_stuck_imaging(self, now: datetime, tree) -> None:
        """PS-77's check, alert only: unsafe for unsafe_stop_grace_s and
        SAFE_LOOP still RUNNING. The armer cannot re-dispatch a sideloaded
        night, so it never stops it; one priority push per episode."""
        if self._unsafe_check_done or self._unsafe_since is None or tree is None:
            return
        grace = int(getattr(self.config, "unsafe_stop_grace_s", 120))
        if (now - self._unsafe_since).total_seconds() < grace:
            return
        self._unsafe_check_done = True
        if not self._safe_loop_running(tree):
            return
        mins = int((now - self._unsafe_since).total_seconds() // 60)
        msg = (f"Unsafe {mins} min but the sideloaded sequence is still "
               "imaging (SAFE_LOOP running). Watch mode does not stop it: "
               "check NINA, or use Stop & Make Safe.")
        self._watch_event("stuck_imaging", msg, now)
        await notify(self.config, msg, title="PhotonScript watching", priority=1, kind="act", safety=True)

    async def _watch_end(self, reason: str, now: datetime) -> None:
        """End of the watched night: the sequence ended, or the dawn
        shutdown time (PS-36 timing) came. Summary push, events, the
        lifecycle chip, then a read-only park + cooler check after the warm
        window. watch_dawn_action="shutdown" runs dawn_shutdown at dawn
        instead (stop, guider stop, warm, park), whose verify follows."""
        w = self.watch if isinstance(self.watch, dict) else {}
        still = []
        if reason == "dawn":
            tree, err = await self._watch_read_state()
            if err is None:
                from photonscript.scheduler.sideload import nina_running
                still = nina_running(tree)
        w["ended"] = {"at": now.replace(microsecond=0).isoformat() + "Z",
                      "reason": reason, "still_running": still[:5]}
        action = str(getattr(self.config, "watch_dawn_action", "verify")
                     or "verify").strip().lower()
        since = str(w.get("since") or "")[11:16]
        stats = (f"watched since {since}Z ({w.get('trigger')}), "
                 f"{int(w.get('pauses') or 0)} unsafe pause(s)")
        if reason == "dawn" and action == "shutdown":
            self._set_state("COMPLETE", "Watched night over: running dawn shutdown")
            report = await self.dawn_shutdown(reason="watched night: dawn")
            self._set_state("COMPLETE", f"Watched night, dawn shutdown: {report}")
            self._watch_event("end", report, now, reason=reason, action=action)
            await self._notify_complete(
                f"Watched night complete ({reason}; {stats}). Dawn shutdown "
                f"ran: {report}. Cooler check follows.",
                reason=f"watched night, {reason}")
            return
        steps = ["watch only: no commands sent"]
        if still:
            steps.append("NINA #1 still running: " + ", ".join(still[:3]))
        self.shutdown = {"at": now.replace(microsecond=0).isoformat() + "Z",
                         "reason": f"watched night: {reason}", "steps": steps,
                         "verify": None, "watched": True}
        delay = self._shutdown_verify_delay_s()
        self._set_state("COMPLETE", f"Watched night over ({reason}): "
                        f"checking park + coolers in {delay // 60} min")
        self._watch_event("end", "; ".join(steps), now, reason=reason,
                          action="verify")
        asyncio.create_task(self._verify_watched(delay_s=delay))
        try:
            from photonscript.scheduler.runs import post_night_warm
            post_night_warm(self.config)
        except Exception as e:  # noqa: BLE001
            logger.warning("post-night grade/thumbnail warm failed: %s", e)
        if still:
            await notify(self.config,
                         f"Watched night at its dawn shutdown time ({stats}) "
                         "but NINA #1 is STILL running "
                         f"({', '.join(still[:3])}). Watch mode sends no "
                         "commands: check NINA, or use Stop & Make Safe.",
                         title="PhotonScript watching", priority=1, kind="act", safety=True)
        else:
            await self._notify_complete(
                f"Watched night complete ({reason}; {stats}). Park "
                f"and cooler check in {delay // 60} min.",
                reason=f"watched night, {reason}")

    async def _verify_watched(self, delay_s: int = 300) -> dict:
        """Read-only end-of-night check for a watched night: every rig's
        cooler OFF and the mount parked. Sends no command (no warm retry,
        unlike _verify_shutdown); one priority push when anything is wrong.
        Never raises."""
        from photonscript.shared.rigs import rig_ids, rig_config, nina_camera_info
        await asyncio.sleep(delay_s)
        rigs: dict = {}
        still_on: list[str] = []
        for rig in rig_ids(self.config):
            try:
                info = await nina_camera_info(rig_config(self.config, rig).nina_base_url)
            except Exception:  # noqa: BLE001
                info = None
            if not info:
                rigs[rig] = "unreachable"
                continue
            on = bool(info.get("CoolerOn", False))
            rigs[rig] = {"cooler_on": on, "temp_c": info.get("Temperature"),
                         "dew_on": info.get("DewHeaterOn")}
            if on:
                still_on.append(rig)
        parked = None
        data = await self._nina("mount_info")
        if isinstance(data, dict):
            m = data.get("Response", data)
            if isinstance(m, dict) and m.get("Connected", True):
                parked = bool(m.get("AtPark", False))
        ok = not still_on and parked is not False
        res = {"at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
               "ok": ok, "rigs": rigs, "parked": parked}
        if self.shutdown is not None:
            self.shutdown["verify"] = res
            self._persist()
        self._watch_event("verify", "ok" if ok else "problem", parked=parked,
                          cooler_on=still_on)
        if not ok:
            bad = []
            if still_on:
                bad.append("cooler STILL ON on " + ", ".join(still_on))
            if parked is False:
                bad.append("mount NOT parked")
            await notify(self.config,
                         "Watched night check: " + " and ".join(bad) + ". "
                         "Watch mode sends no commands: use Stop & Make Safe "
                         "or check NINA.",
                         title="PhotonScript shutdown warning", priority=1, kind="act", safety=True)
        return res

    # -- PS-64: operator Pause / Resume -----------------------------------------
    #
    # 2026-09-26: a PHD2 Calibration Assistant slew left the mount at Dec 0
    # while the sequence kept shooting "Cat's Eye" subs; the only ways to
    # stop were Remote Desktop or Stop & Make Safe (warm + park). Pause stops
    # NINA #1 after its current sub and keeps tracking, cooler and PHD2;
    # Resume re-dispatches the remainder (the PS-77 / PS-93 path), so goals
    # and planning stay right. A watched sideload (PS-136) is never
    # commanded: its pause only mutes the guiding watchdog.

    def _pause_event(self, value: str, detail: str = "",
                     now: datetime | None = None, **extra) -> None:
        """One kind "operator_pause" line in runs/<night>_events.jsonl."""
        try:
            from photonscript.shared.night_events import events_path
            from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
            now = now or datetime.utcnow()
            append_jsonl(events_path(self.config, night_of(self.config, now)),
                         {"t": iso_z(now), "rig": "rc16", "src": "photonscript",
                          "kind": "operator_pause", "value": value,
                          "detail": detail, **extra})
        except Exception as e:  # noqa: BLE001
            logger.warning("pause event (%s) not logged: %s", value, e)

    def _cancel_pause_wait(self) -> bool:
        """Cancel a pending stop-after-exposure wait. True if one was."""
        t = getattr(self, "_pause_task", None)
        self._pause_task = None
        if t is not None and not t.done():
            t.cancel()
            return True
        return False

    def _piggy_enabled(self) -> bool:
        try:
            from photonscript.shared.rigs import PIGGYBACK, rig_ids
            return PIGGYBACK in rig_ids(self.config)
        except Exception:  # noqa: BLE001
            return False

    def _reset_guiding_watchdog(self) -> None:
        self._guiding_alerted = False
        self._not_locked_ticks = 0
        self._not_locked_since = None
        self._guiding_recovered = self._guiding_escalated = False

    async def pause(self, piggy: str = "keep", when: str = "after_exposure",
                    now: datetime | None = None, by: str = "the operator") -> dict:
        """Operator pause. RUNNING: PAUSED_OPERATOR now, NINA #1's sequence
        is stopped in the background after its current sub (when="now":
        at once); piggy="pause" stops the Piggy-600 the same way (default
        "keep": it keeps imaging). WATCHING: alert-only, the guiding
        watchdog is muted and nothing is sent to NINA. by: who paused, for
        the texts (PS-324: the mount fault stop). Returns {"ok",
        "detail", **status}."""
        now = now or datetime.utcnow()
        piggy = "pause" if str(piggy or "").strip().lower() == "pause" else "keep"
        when = "now" if str(when or "").strip().lower() == "now" else "after_exposure"
        if self.state == WATCH_STATE:
            w = self.watch if isinstance(self.watch, dict) else {}
            self.watch = w
            if w.get("operator_paused"):
                return {**self.status(), "ok": False,
                        "detail": "the watched night is already paused"}
            w["operator_paused"] = {"since": now.replace(microsecond=0).isoformat() + "Z"}
            msg = ("Watching, paused by the operator: guiding alerts muted. "
                   "Nothing was sent to NINA: pause the sideloaded sequence "
                   "in NINA itself.")
            self._set_state(WATCH_STATE, msg)
            self._pause_event("pause", msg, now, mode="watch")
            await notify(self.config, "PAUSED (watching): guiding alerts muted "
                         "by the operator. The sideloaded sequence is NINA's: "
                         "PhotonScript sent no command.",
                         title="PhotonScript paused", kind="info")
            return {**self.status(), "ok": True, "detail": msg}
        if self.state != "RUNNING":
            return {**self.status(), "ok": False,
                    "detail": f"armer is {self.state}: pause only while "
                              "RUNNING (or WATCHING)"}
        if piggy == "pause" and not self._piggy_enabled():
            piggy = "keep"
        self.pause_info = {"since": now.replace(microsecond=0).isoformat() + "Z",
                      "phase": "stopping", "when": when, "piggy": piggy,
                      "rigs": {}, "parked": False, "by": by}
        what = ("now" if when == "now" else "after the current sub")
        msg = ((f"Pausing (by {by})" if by != "the operator" else "Pausing")
               + f": NINA #1 stops {what}"
               + ("; Piggy-600 too" if piggy == "pause" else
                  "; Piggy-600 keeps imaging")
               + ". Cooler, tracking and guiding stay on.")
        self._set_state(PAUSE_STATE, msg)
        self._pause_event("request", msg, now, when=when, piggy=piggy, by=by)
        self._pause_task = asyncio.create_task(self._finish_pause())
        return {**self.status(), "ok": True, "detail": msg}

    async def _finish_pause(self) -> None:
        """The background half of pause(): wait for each rig's sub to end,
        stop its sequence, report. A failed RC16 stop goes back to RUNNING
        (NINA may still be imaging) with a priority push. Never raises
        (except CancelledError from resume)."""
        from photonscript.scheduler import night_pause as np_
        p = self.pause_info if isinstance(self.pause_info, dict) else {}
        when = p.get("when", "after_exposure")

        async def rc16_cam():
            data = await self._nina("camera_info")
            pl = data.get("Response", data) if isinstance(data, dict) else None
            return pl if isinstance(pl, dict) else None

        async def rc16_stop():
            return await self._nina("sequence_stop") is not None

        jobs = {"rc16": np_.stop_after_exposure(rc16_cam, rc16_stop, when=when)}
        if p.get("piggy") == "pause":
            try:
                from photonscript.shared.rigs import PIGGYBACK, rig_config
                base = rig_config(self.config, PIGGYBACK).nina_base_url
                jobs["piggyback"] = np_.stop_after_exposure(
                    lambda: np_.camera_info(base), lambda: np_.sequence_stop(base),
                    when=when)
            except Exception as e:  # noqa: BLE001
                logger.warning("pause: Piggy-600 not stopped: %s", e)
        results = await asyncio.gather(*jobs.values(), return_exceptions=True)
        rigs = {}
        for rig, res in zip(jobs, results):
            rigs[rig] = (res if isinstance(res, dict)
                         else {"ok": False, "how": f"error: {res}", "waited_s": 0})
        now = datetime.utcnow()
        p["rigs"] = rigs
        rc = rigs.get("rc16") or {}
        if self.state != PAUSE_STATE:
            return   # disarmed / dawn while waiting
        if not rc.get("ok"):
            self.pause_info = None
            what = "Restart" if p.get("restart") else "Pause"
            msg = (f"{what} FAILED: NINA #1 sequence stop failed ({self.detail}); "
                   "still RUNNING, NINA may still be imaging")
            self._set_state("RUNNING", msg)
            self._pause_event("failed", msg, now, rigs=rigs)
            if p.get("restart"):
                self._restart_event("failed", msg, now, step="stop")
                self.last_restart = {"at": _iso(now), "ok": False, "detail": msg}
            await notify(self.config, msg + ". Use Stop & Make Safe or NINA.",
                         title=f"PhotonScript {what.lower()} FAILED", priority=1, kind="act")
            return
        p["phase"] = "paused"
        p["stopped_at"] = now.replace(microsecond=0).isoformat() + "Z"
        if p.get("restart"):
            # PS-143: a Restart tonight from now: re-plan and re-dispatch
            self.pause_info = p
            self._restart_event("stopped", f"NINA #1 {np_.describe(rc)}", now,
                                rigs=rigs)
            await self._restart_dispatch(now, p)
            return
        pb = rigs.get("piggyback")
        pb_txt = ("Piggy-600 keeps imaging" if pb is None
                  else "Piggy-600 " + np_.describe(pb))
        by = p.get("by") or "the operator"
        msg = (f"Paused by {by}: RC16 {np_.describe(rc)}; {pb_txt}. "
               "Cooler, tracking and guiding kept; Resume re-dispatches the "
               "remainder.")
        self.pause_info = p
        self._set_state(PAUSE_STATE, msg)
        self._pause_event("stopped", msg, now, rigs=rigs)
        left = (self._dawn() - now).total_seconds() / 3600
        await notify(self.config, f"PAUSED by {by}: RC16 "
                     f"{np_.describe(rc)}; {pb_txt}. Cooler, tracking and PHD2 "
                     f"stay on, nothing parked. {max(0.0, left):.1f} h of dark "
                     "left; Resume on the dashboard re-dispatches the remainder.",
                     title="PhotonScript paused",
                     priority=(1 if pb is not None and not pb.get("ok") else 0), kind="info")

    async def resume(self, now: datetime | None = None) -> dict:
        """Undo pause(). Before the stop happened: cancel the wait, RUNNING
        again (nothing was stopped). After it: the mid-night re-dispatch of
        the remainder (as after a PS-77 safety stop), plus the Piggy-600
        companion when this pause stopped it. Refused with under
        RESUME_MIN_REMAINING_MIN of dark left (the dawn shutdown still runs
        from PAUSED_OPERATOR). Returns {"ok", "detail", **status}."""
        now = now or datetime.utcnow()
        if self.state == WATCH_STATE:
            w = self.watch if isinstance(self.watch, dict) else {}
            if not w.get("operator_paused"):
                return {**self.status(), "ok": False,
                        "detail": "the watched night is not paused"}
            w.pop("operator_paused", None)
            self._reset_guiding_watchdog()
            msg = "Watching: resumed by the operator, guiding alerts back on"
            self._set_state(WATCH_STATE, msg)
            self._pause_event("resume", msg, now, mode="watch")
            await notify(self.config, "RESUMED (watching): guiding alerts back "
                         "on.", title="PhotonScript resumed", kind="info")
            return {**self.status(), "ok": True, "detail": msg}
        if self.state != PAUSE_STATE:
            return {**self.status(), "ok": False,
                    "detail": f"armer is {self.state}, not paused"}
        p = self.pause_info if isinstance(self.pause_info, dict) else {}
        if p.get("phase") == "stopping":
            self._cancel_pause_wait()
            self.pause_info = None
            msg = "Resumed before the stop: the sequence kept running"
            self._set_state("RUNNING", msg)
            self._pause_event("resume", msg, now, redispatched=False)
            await notify(self.config, "RESUMED: the pause was cancelled before "
                         "NINA was stopped; nothing changed.",
                         title="PhotonScript resumed", kind="info")
            return {**self.status(), "ok": True, "detail": msg,
                    "redispatched": False}
        if p.get("phase") == "resuming":
            return {**self.status(), "ok": False,
                    "detail": "already re-dispatching: " + str(self.detail or "")}
        left_min = (self._dawn() - now).total_seconds() / 60
        if left_min < RESUME_MIN_REMAINING_MIN:
            return {**self.status(), "ok": False,
                    "detail": f"only {max(0, int(left_min))} min of dark left: "
                              "not re-dispatching (the dawn shutdown will run)"}
        # 2026-10-13: the re-dispatch first waits (up to STOP_IDLE_MAX_WAIT_S)
        # for NINA #1 to wind down, so it runs in the background like
        # _finish_pause; the request returns now and the dashboard follows
        # pause.phase "resuming" and pause.resume.step
        p["phase"] = "resuming"
        p["resume"] = {"requested": _iso(now), "step": "waiting for NINA #1 to stop"}
        self.pause_info = p
        msg = ("Resuming: waiting for NINA #1 to stop, then the remainder is "
               "re-dispatched")
        self._set_state(PAUSE_STATE, msg)
        self._pause_event("resume_request", msg, now)
        self._pause_task = asyncio.create_task(self._finish_resume(now, p))
        return {**self.status(), "ok": True, "detail": msg, "pending": True}

    async def _finish_resume(self, now: datetime, p: dict) -> None:
        """The background half of resume(): re-dispatch the remainder (after
        NINA #1 has wound down) and the Piggy-600 companion when the pause
        stopped it. A failure stays PAUSED_OPERATOR (phase "paused"): Resume
        again. Never raises (except CancelledError: dawn, disarm, stop)."""
        self._reset_guiding_watchdog()
        try:
            ok = await self._dispatch_and_start(companion=False, fail_state=None)
        except Exception as e:  # noqa: BLE001
            logger.exception("resume re-dispatch failed")
            self.detail, ok = f"error: {e}", False
        if self.state != PAUSE_STATE:
            return   # disarmed / dawn while re-dispatching
        now = datetime.utcnow()
        left_min = (self._dawn() - now).total_seconds() / 60
        if not ok:
            p["phase"] = "paused"
            p.pop("resume", None)
            self.pause_info = p
            msg = f"Resume FAILED: re-dispatch failed ({self.detail}); still paused"
            self._set_state(PAUSE_STATE, msg)
            self._pause_event("resume_failed", msg, now)
            return
        pb = (p.get("rigs") or {}).get("piggyback")
        pb_txt = "Piggy-600 untouched"
        if p.get("piggy") == "pause" and isinstance(pb, dict) and pb.get("ok"):
            pbc = await self._dispatch_piggyback_companion(reason="resume")
            pb_txt = self._companion_redispatch_text(pbc)
        self.pause_info = None
        self._unsafe_since = self._safe_since = None
        msg = f"Resumed by the operator: remainder re-dispatched; {pb_txt}"
        self._set_state("RUNNING", msg)
        self._pause_event("resume", msg, now, redispatched=True, piggy=pb_txt)
        await notify(self.config, f"RESUMED by the operator: the remainder is "
                     f"re-dispatched ({max(0.0, left_min) / 60:.1f} h of dark left); "
                     f"{pb_txt}.", title="PhotonScript resumed", kind="info")

    async def _paused_tick(self, now: datetime) -> None:
        """PAUSED_OPERATOR tick. Dawn: the normal dawn shutdown (as from
        PAUSED_UNSAFE). Safety is recorded and watched; unsafe for
        unsafe_stop_grace_s once stopped = park (PS-77's rule: nothing else
        would park before the roof closes), one push. Safe: the cooler nanny
        keeps the setpoint. The guiding watchdog does not run."""
        if now >= self._dawn() + timedelta(minutes=30):
            self._cancel_pause_wait()
            self._set_state("COMPLETE", "Dawn while paused by the operator: "
                                        "running dawn shutdown")
            report = await self.dawn_shutdown(reason="dawn while operator-paused")
            self.pause_info = None
            self._set_state("COMPLETE", f"Dawn shutdown: {report}")
            await self._notify_complete(
                f"Night ended while paused by the operator: dawn shutdown ran: "
                f"{report}", reason="dawn, paused by the operator")
            return
        safe = await self._is_safe()
        self._record_safety(safe, now)
        eff = await self._effective_safe(safe, now)   # dropout grace
        await self._watch_safety_monitor(now, safe)
        p = self.pause_info if isinstance(self.pause_info, dict) else {}
        if eff is False:
            if self._unsafe_since is None:
                self._unsafe_since = now
            grace = int(getattr(self.config, "unsafe_stop_grace_s", 120))
            if (p.get("phase") == "paused" and not p.get("parked")
                    and (now - self._unsafe_since).total_seconds() >= grace):
                ok = await self._nina("mount_park") is not None
                p["parked"] = bool(ok)
                self.pause_info = p
                cov = await self._close_piggy_cover()   # PS-189
                msg = (f"Paused and unsafe: mount park {'ok' if ok else 'FAILED'}"
                       + (f", {cov}" if cov else "")
                       + " (cooler kept on; Resume re-dispatches)")
                self._set_state(PAUSE_STATE, msg)
                self._pause_event("park_unsafe", msg, now, ok=ok)
                if ok:
                    self._park_stick_later("paused-unsafe park")   # PS-238
                await notify(self.config, f"Unsafe while paused: {msg}.",
                             title="PhotonScript paused", priority=1, kind="info" if ok else "act", safety=not ok)
            return
        self._unsafe_since = None
        if safe is True and p.get("phase") == "paused":
            await self._reconcile_cooler(now)

    # -- PS-143: Restart tonight from now ---------------------------------------
    # Goals changed mid-night (a target added, a priority or filter mix
    # edited, a mosaic created): re-plan the remainder of tonight from the
    # current goals and re-dispatch it through the PS-64 resume path
    # (_dispatch_and_start(companion=False)). From RUNNING it first stops NINA
    # #1 after the current sub exactly as Pause does (PAUSED_OPERATOR with a
    # "restart" mark, so a PhotonScript restart mid-wait still finishes it).
    # Never warms, parks or turns a cooler off: tracking, cooler and PHD2
    # keep running across the stop; the new sequence's start area connects
    # and cools (already cool) and its targets slew, center, AF and start
    # guiding as after any resume. The Piggy-600 keeps imaging (a pause that
    # had stopped it gets its companion back, as Resume does).

    def _restart_event(self, value: str, detail: str = "",
                       now: datetime | None = None, **extra) -> None:
        """One kind "restart" line in runs/<night>_events.jsonl."""
        try:
            from photonscript.shared.night_events import events_path
            from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
            now = now or datetime.utcnow()
            append_jsonl(events_path(self.config, night_of(self.config, now)),
                         {"t": iso_z(now), "rig": "rc16", "src": "photonscript",
                          "kind": "restart", "value": value, "detail": detail,
                          **extra})
        except Exception as e:  # noqa: BLE001
            logger.warning("restart event (%s) not logged: %s", value, e)

    def _restart_status(self) -> dict | None:
        """The pending restart (waiting for the sub to end), else the last
        restart result, for the dashboard."""
        p = getattr(self, "pause_info", None)
        if self.state == PAUSE_STATE and isinstance(p, dict) and p.get("restart"):
            return {**p["restart"], "pending": True}
        return getattr(self, "last_restart", None)

    @staticmethod
    def _calibration_busy() -> str | None:
        """The rig a calibration capture job runs on (PS-113), else None."""
        try:
            from photonscript.scheduler.calibration_capture import busy
            for rig in ("rc16", "piggyback"):
                if busy(rig):
                    return rig
        except Exception:  # noqa: BLE001
            return None
        return None

    # -- 2026-10-14: code update while PAUSED_OPERATOR -------------------------
    # POST /api/update?allow_paused=true (deploy.ps1 -AllowPaused): restart
    # for an update while the operator holds the night (2026-10-14: a TPoint
    # run in TheSky). Only when the pause is settled and both NINAs read idle;
    # restore() brings it back PAUSED_OPERATOR with no device command.

    async def _nina2_running(self) -> list[str] | None:
        """NINA #2's RUNNING items ([] = idle, or no Piggy-600 enabled),
        None when its state cannot be read."""
        from photonscript.shared.rigs import PIGGYBACK, rig_config, rig_ids
        if PIGGYBACK not in rig_ids(self.config):
            return []
        from photonscript.scheduler.sideload import (nina_running,
                                                     read_sequence_state)
        try:
            tree, _err = await read_sequence_state(
                rig_config(self.config, PIGGYBACK).nina_base_url)
        except Exception:  # noqa: BLE001
            return None
        return None if tree is None else nina_running(tree)

    async def update_paused_blockers(self) -> list[str]:
        """Why a PAUSED_OPERATOR night may not restart for an update now.
        Empty = go. Read only; fails closed (an unreadable NINA blocks)."""
        if self.state != PAUSE_STATE:
            return [f"armer is {self.state}, not {PAUSE_STATE}"]
        p = self.pause_info if isinstance(self.pause_info, dict) else {}
        why = []
        if p.get("phase") != "paused":
            why.append(f"the pause is {p.get('phase') or 'unknown'}, not "
                       "settled: wait until it reads paused")
        if p.get("restart") or p.get("resume"):
            why.append("a Restart / Resume re-dispatch is in flight")
        t = getattr(self, "_pause_task", None)
        if t is not None and not t.done():
            why.append("a pause / resume step is still running")
        cal = self._calibration_busy()
        if cal:
            why.append(f"a calibration capture job runs on {cal}")
        if why:
            return why
        r1 = await self._nina1_running()
        if r1 is None:
            why.append("NINA #1 sequence state unreadable")
        elif r1:
            why.append("NINA #1 is running " + ", ".join(r1[:3]))
        r2 = await self._nina2_running()
        if r2 is None:
            why.append("NINA #2 sequence state unreadable")
        elif r2:
            why.append("NINA #2 is running " + ", ".join(r2[:3])
                       + " (the pause kept the Piggy-600 imaging)")
        return why

    def prepare_update_restart(self, now: datetime | None = None) -> dict:
        """Mark the pause and hand self-update its one-shot allowance. Sends
        nothing to any device; the state stays PAUSED_OPERATOR."""
        now = now or datetime.utcnow()
        p = self.pause_info if isinstance(self.pause_info, dict) else {}
        rec = {"requested": _iso(now), "night_of": self.plan.get("night_of")}
        p["update_restart"] = rec
        self.pause_info = p
        self._persist()
        from photonscript.shared.updater import write_paused_allowance
        write_paused_allowance(self.config, self.plan.get("night_of"),
                               p.get("since"))
        self._pause_event("update_restart", "restart for an update while "
                          "paused: the pause is restored after it", now)
        return rec

    # -- 2026-11-08: code update while PAUSED_UNSAFE with the roof closed ------
    # The 11-08 deploy (38cb967) was refused at 01:52Z: clouds, roof shut,
    # RC16 parked, nothing could image for hours. allow_paused now also
    # covers PAUSED_UNSAFE, but only when the safety monitor itself reads
    # unsafe (the roof is closed) and NINA reads the mount parked. restore()
    # reattaches PAUSED_UNSAFE as after any mid-night restart (connect-only;
    # the safety monitor still gates the resume).

    async def update_unsafe_blockers(self) -> list[str]:
        """Why a PAUSED_UNSAFE night may not restart for an update now.
        Empty = go. Read only; fails closed (anything unreadable blocks)."""
        if self.state != "PAUSED_UNSAFE":
            return [f"armer is {self.state}, not PAUSED_UNSAFE"]
        why = []
        cal = self._calibration_busy()
        if cal:
            why.append(f"a calibration capture job runs on {cal}")
        data = await self._nina("safety")
        s = data.get("Response", data) if isinstance(data, dict) else None
        if not isinstance(s, dict) or s.get("Connected") is not True:
            why.append("the safety monitor is unreadable or disconnected "
                       "(cannot confirm the roof is closed)")
        elif s.get("IsSafe") is not False:
            why.append("the safety monitor reads safe: the roof may be open "
                       "or opening")
        data = await self._nina("mount_info")
        m = data.get("Response", data) if isinstance(data, dict) else None
        if not isinstance(m, dict) or m.get("Connected") is not True:
            why.append("NINA #1 mount unreadable or disconnected (cannot "
                       "confirm it is parked)")
        elif m.get("AtPark") is not True:
            why.append("the mount is not parked yet")
        return why

    def prepare_unsafe_update_restart(self, now: datetime | None = None) -> dict:
        """Hand self-update its one-shot allowance for this PAUSED_UNSAFE
        night. Sends nothing to any device; the state stays PAUSED_UNSAFE."""
        now = now or datetime.utcnow()
        from photonscript.shared.updater import write_paused_allowance
        return write_paused_allowance(self.config, self.plan.get("night_of"),
                                      None, state="PAUSED_UNSAFE")

    async def restart(self, when: str = "after_exposure",
                      now: datetime | None = None) -> dict:
        """Restart tonight from now. RUNNING: stop NINA #1 after the current
        sub (when="now": at once), then re-plan and re-dispatch.
        PAUSED_OPERATOR: re-plan and re-dispatch now (or as soon as the
        pause's stop is done). Refused while WATCHING (the sideload is
        NINA's), while a calibration capture job runs, in any other state,
        and with under RESUME_MIN_REMAINING_MIN of dark left. Returns
        {"ok", "detail", **status}."""
        now = now or datetime.utcnow()
        when = "now" if str(when or "").strip().lower() == "now" else "after_exposure"

        def refuse(detail: str) -> dict:
            self._restart_event("refused", detail, now, state=self.state)
            return {**self.status(), "ok": False, "detail": detail}

        if self.state == WATCH_STATE:
            return refuse(
                "a sideloaded night is NINA's: PhotonScript never re-dispatches "
                "it. Build the rest of tonight with the sideload preview "
                "(GET /api/sequence/sideload/preview) and sideload that instead.")
        cal = self._calibration_busy()
        if cal:
            return refuse(f"a calibration capture job is running on the {cal}: "
                          "restart after it finishes (or cancel it)")
        if self.state not in ("RUNNING", PAUSE_STATE):
            hint = {"ARMED": " (not dispatched yet: pre-config plans from the "
                             "current goals anyway)",
                    "PAUSED_UNSAFE": " (unsafe: the armer resumes or "
                                     "re-dispatches by itself once safe)"}
            return refuse(f"armer is {self.state}: Restart tonight from now "
                          "needs a running or operator-paused night"
                          + hint.get(self.state, ""))
        left_min = (self._dawn() - now).total_seconds() / 60
        if left_min < RESUME_MIN_REMAINING_MIN:
            return refuse(f"only {max(0, int(left_min))} min of dark left: not "
                          "re-dispatching (the dawn shutdown will run)")
        req = {"requested": _iso(now), "when": when, "from": self.state}
        if self.state == "RUNNING":
            self.pause_info = {"since": _iso(now), "phase": "stopping",
                               "when": when, "piggy": "keep", "rigs": {},
                               "parked": False, "restart": req}
            what = "now" if when == "now" else "after the current sub"
            msg = (f"Restarting tonight from now: NINA #1 stops {what}, then "
                   "the rest of tonight is re-planned from the current goals "
                   "and re-dispatched. Cooler, tracking and guiding stay on; "
                   "nothing parks or warms; the Piggy-600 keeps imaging.")
            self._set_state(PAUSE_STATE, msg)
            self._restart_event("request", msg, now, when=when, from_state="RUNNING")
            self._pause_task = asyncio.create_task(self._finish_pause())
            return {**self.status(), "ok": True, "detail": msg, "pending": True}
        p = self.pause_info if isinstance(self.pause_info, dict) else {}
        if p.get("phase") == "resuming":
            return refuse("already re-dispatching (a Resume or Restart is waiting "
                          "for NINA #1): " + str(self.detail or ""))
        p["restart"] = req
        self.pause_info = p
        if p.get("phase") == "stopping":
            msg = ("Restart requested: the pause's stop is still waiting for "
                   "the sub to end; the rest of tonight is re-planned and "
                   "re-dispatched as soon as NINA #1 has stopped.")
            self._set_state(PAUSE_STATE, msg)
            self._restart_event("request", msg, now, when=when,
                                from_state=PAUSE_STATE, phase="stopping")
            return {**self.status(), "ok": True, "detail": msg, "pending": True}
        self._restart_event("request", "from an operator pause (NINA #1 "
                            "already stopped)", now, from_state=PAUSE_STATE)
        # 2026-10-13: the re-dispatch waits for NINA #1 to wind down (up to
        # STOP_IDLE_MAX_WAIT_S): in the background, as from RUNNING
        p["phase"] = "resuming"
        req["step"] = "waiting for NINA #1 to stop"
        msg = ("Restarting tonight from now: waiting for NINA #1 to stop, then "
               "the rest of tonight is re-planned and re-dispatched")
        self._set_state(PAUSE_STATE, msg)
        self._pause_task = asyncio.create_task(self._restart_dispatch(now, p))
        return {**self.status(), "ok": True, "detail": msg, "pending": True}

    async def _restart_dispatch(self, now: datetime, p: dict) -> dict:
        """NINA #1 is stopped: re-plan and re-dispatch the remainder. A
        failure stays PAUSED_OPERATOR (stopped, nothing parked): Resume or
        Restart again. Returns {"ok", "detail", "redispatched"}. The restart
        mark stays on pause_info while it runs (the dashboard's progress)."""
        p["phase"] = "resuming"
        if isinstance(p.get("restart"), dict):
            p["restart"].setdefault("step", "waiting for NINA #1 to stop")
        left_min = (self._dawn() - now).total_seconds() / 60
        if left_min < RESUME_MIN_REMAINING_MIN:
            p.pop("restart", None)
            p["phase"] = "paused"
            self.pause_info = p
            msg = (f"Restart not dispatched: only {max(0, int(left_min))} min of "
                   "dark left; staying paused (the dawn shutdown will run)")
            self._set_state(PAUSE_STATE, msg)
            self._restart_event("failed", msg, now, step="dark")
            self.last_restart = {"at": _iso(now), "ok": False, "detail": msg}
            await notify(self.config, msg + ".", title="PhotonScript restart", kind="info")
            return {"ok": False, "detail": msg, "redispatched": False}
        self._reset_guiding_watchdog()
        try:
            ok = await self._dispatch_and_start(companion=False, fail_state=None)
        except Exception as e:  # noqa: BLE001
            logger.exception("restart re-dispatch failed")
            self.detail, ok = f"error: {e}", False
        p.pop("restart", None)
        p["phase"] = "paused"
        if self.state != PAUSE_STATE:
            return {"ok": False, "detail": f"armer went {self.state} while "
                    "re-dispatching", "redispatched": False}
        now = datetime.utcnow()
        if not ok:
            # _dispatch_and_start already pushed the failure (priority)
            self.pause_info = p
            msg = (f"Restart FAILED: re-dispatch failed ({self.detail}); paused "
                   "with NINA #1 stopped (nothing parked or warmed). Resume or "
                   "Restart tonight from now again.")
            self._set_state(PAUSE_STATE, msg)
            self._restart_event("failed", msg, now, step="dispatch")
            self.last_restart = {"at": _iso(now), "ok": False, "detail": msg}
            return {"ok": False, "detail": msg, "redispatched": False}
        pb = (p.get("rigs") or {}).get("piggyback")
        pb_txt = "Piggy-600 untouched"
        if p.get("piggy") == "pause" and isinstance(pb, dict) and pb.get("ok"):
            pbc = await self._dispatch_piggyback_companion(reason="restart")
            pb_txt = self._companion_redispatch_text(pbc)
        self.pause_info = None
        self._unsafe_since = self._safe_since = None
        names = list(getattr(self, "last_dispatch_targets", None) or [])
        tg = ", ".join(names[:6]) + (f" (+{len(names) - 6} more)" if len(names) > 6 else "")
        msg = (f"Restarted tonight from now: re-planned from the current goals "
               f"and re-dispatched ({tg or 'plan'}); {pb_txt}")
        self._set_state("RUNNING", msg)
        self._restart_event("dispatched", msg, now, targets=names, piggy=pb_txt)
        self.last_restart = {"at": _iso(now), "ok": True, "detail": msg,
                             "targets": names}
        await notify(self.config, f"RESTARTED tonight from now: the remainder is "
                     f"re-planned from the current goals ({tg or 'plan'}) and "
                     f"re-dispatched, {left_min / 60:.1f} h of dark left. Cooler "
                     f"and tracking kept; nothing parked or warmed; {pb_txt}.",
                     title="PhotonScript restarted", kind="info")
        return {"ok": True, "detail": msg, "redispatched": True}


    # -- state machine loop ----------------------------------------------------

    # -- PS-77: unsafe but still imaging ------------------------------------------

    @staticmethod
    def _safe_loop_running(tree) -> bool:
        """True if NINA's /sequence/json tree shows SAFE_LOOP (the imaging
        half of the night loop) RUNNING. ninaAPI names containers
        '<Name>_Container', so match the prefix."""
        found = False

        def walk(node):
            nonlocal found
            if found or not isinstance(node, dict):
                return
            if (str(node.get("Name", "")).startswith("SAFE_LOOP")
                    and str(node.get("Status", "")).upper() == "RUNNING"):
                found = True
                return
            for child in node.get("Items") or []:
                walk(child)

        for top in tree if isinstance(tree, list) else [tree]:
            walk(top)
        return found

    async def _maybe_stop_stuck_imaging(self, now: datetime) -> None:
        """Defense in depth for 2026-09-26 (roof closed 11:39Z, RC16 shot OIII
        lights until the dawn shutdown's stop at 12:18Z). Once the monitor has
        read unsafe for unsafe_stop_grace_s, look at NINA's tree: if SAFE_LOOP
        is still RUNNING the night loop never left imaging, so stop the
        sequence, stop guiding and park. The cooler is left at setpoint (no
        warm) so a re-dispatch can image straight away. A tree that cannot be
        read three ticks running is treated as imaging (fail safe). One
        verdict per unsafe episode."""
        if (not getattr(self.config, "unsafe_stop_enabled", True)
                or self._unsafe_check_done or self._unsafe_since is None):
            return
        grace = int(getattr(self.config, "unsafe_stop_grace_s", 120))
        if (now - self._unsafe_since).total_seconds() < grace:
            return
        data = await self._nina("sequence_json")
        tree = None if data is None else data.get("Response", data) \
            if isinstance(data, dict) else data
        if tree is None:
            self._unsafe_tree_misses += 1
            if self._unsafe_tree_misses < 3:
                return
            imaging, why = True, "NINA sequence tree unreadable"
        else:
            imaging = self._safe_loop_running(tree)
            why = "SAFE_LOOP still running"
        self._unsafe_check_done = True
        if not imaging:
            logger.info("unsafe-stop check: NINA night loop left SAFE_LOOP "
                        "on its own; nothing to do")
            return
        steps = []
        for label, key in (("stop", "sequence_stop"), ("guider stop", "guider_stop"),
                           ("park", "mount_park")):
            ok = await self._nina(key) is not None
            steps.append(f"{label} {'ok' if ok else 'FAILED'}")
        cov = await self._close_piggy_cover()   # PS-189
        if cov:
            steps.append(cov)
        self._unsafe_stopped = True
        mins = int((now - self._unsafe_since).total_seconds() // 60)
        report = " | ".join(steps)   # ASCII: it goes into pushes
        self._set_state("PAUSED_UNSAFE",
                        f"Unsafe {mins} min and NINA kept imaging ({why}): "
                        f"armer stopped the sequence ({report}); cooler kept "
                        "on, re-dispatch when safe")
        logger.warning("PS-77 unsafe stop after %d min (%s): %s", mins, why,
                       report)
        if "park ok" in report:
            self._park_stick_later("unsafe stop")   # PS-238
        # NINA ignored an unsafe roof: a safety act even when the park was ok
        await notify(self.config,
                     f"SAFETY STOP: unsafe for {mins} min but NINA was still "
                     f"imaging ({why}). Armer stopped the sequence, stopped "
                     f"guiding and parked: {report}. Cooler kept at setpoint; "
                     "the remainder is re-dispatched once it has been safe "
                     f"for {int(getattr(self.config, 'safety_confirm_seconds', 120))} s.",
                     title="PhotonScript SAFETY STOP", priority=1, kind="act", safety=True)

    async def _resume_after_safety_stop(self, now: datetime) -> None:
        """Safe again after an armer safety stop: nothing is running in NINA,
        so resuming means re-dispatching. Same confirm-safe debounce as the
        sequence's own UNSAFE branch, and no resume with too little dark
        left (the dawn shutdown still runs from PAUSED_UNSAFE)."""
        if self._safe_since is None:
            self._safe_since = now
        confirm = int(getattr(self.config, "safety_confirm_seconds", 120))
        held = (now - self._safe_since).total_seconds()
        if held < confirm:
            msg = f"Safe again, confirming ({int(held)}/{confirm} s)"
            if self.detail != msg:
                self._set_state("PAUSED_UNSAFE", msg)
            return
        left_min = (self._dawn() - now).total_seconds() / 60
        if left_min < RESUME_MIN_REMAINING_MIN:
            msg = (f"Safe again but only {max(0, int(left_min))} min of dark "
                   "left: not re-dispatching; dawn shutdown will run")
            if self.detail != msg:
                self._set_state("PAUSED_UNSAFE", msg)
            return
        if await self._dispatch_and_start(companion=False, fail_state=None):
            self._unsafe_stopped = False
            self._unsafe_since = self._safe_since = None
            self._set_state("RUNNING", "Safe again: remainder re-dispatched "
                                       "after the armer safety stop")
            await notify(self.config,
                         f"RESUMED: safe for {confirm} s, re-dispatched the "
                         f"remainder ({left_min / 60:.1f} h of dark left).",
                         title="PhotonScript resumed", kind="info")
        else:
            # Stay PAUSED so the dawn shutdown still runs; retry next tick.
            self._safe_since = None
            self._set_state("PAUSED_UNSAFE",
                            f"Re-dispatch after safety stop FAILED "
                            f"({self.detail}); retrying")

    # -- PS-91 / PS-92: guide-camera hot-pixel map + unguided fallback ----------

    HOTPIX_LEAD_MIN = 30   # map window: this long before pre-config

    async def _maybe_hotpix_map(self, now: datetime, why: str) -> None:
        """Refresh the guide-camera hot-pixel map while the roof is closed
        (safety reads unsafe), at most one try per night, in the background.
        guide_hotpix.maybe_capture skips a current map and a busy or absent
        PHD2 by itself. Never raises, never blocks the tick."""
        if not getattr(self.config, "guard_enabled", True):
            return
        night = self.plan.get("night_of") or f"{now:%Y-%m-%d}"
        if self._hotpix_tried == night:
            return
        self._hotpix_tried = night

        async def _run():
            try:
                from photonscript.telescope_agent.guide_hotpix import maybe_capture
                res = await maybe_capture(self.config, why)
                logger.info("hot-pixel map (%s): %s", why, res)
            except Exception as e:  # noqa: BLE001
                logger.warning("hot-pixel map (%s) failed: %s", why, e)
        asyncio.create_task(_run())

    async def fallback_unguided(self, reason: str) -> bool:
        """Switch the rest of tonight to unguided (PS-91 recovery failure /
        PS-92 self-test FAIL): guiding_override="unguided", stop the sequence
        and the guider, re-dispatch the remainder (companion untouched).
        Once per night, RUNNING only.

        Reached with the default config only from a PHD2_CALIBRATION slot
        that failed twice and left PHD2 uncalibrated (phd2_calmanager,
        2026-10-14); guard_on_fail and selftest_on_fail default to "alert".
        The re-dispatch caps the unguided subs (guide_fallback.cap_targets)."""
        night = self.plan.get("night_of")
        if self.state != "RUNNING" or not night or self._fallback_night == night:
            return False
        if not self._use_guiding():
            # PS-66: already unguided, nothing to fall back from
            logger.info("unguided fallback (%s) skipped: night is already "
                        "unguided", reason)
            return False
        self._fallback_night = night
        self.guiding_override = "unguided"
        self._persist()
        steps = []
        for label, key in (("stop", "sequence_stop"), ("guider stop", "guider_stop")):
            ok = await self._nina(key) is not None
            steps.append(f"{label} {'ok' if ok else 'FAILED'}")
        ok = await self._dispatch_and_start(companion=False, fail_state=None)
        steps.append(f"re-dispatch {'ok' if ok else 'FAILED'}")
        report = "; ".join(steps)
        self._set_state("RUNNING", f"Unguided fallback ({reason}): {report}")
        logger.warning("unguided fallback (%s): %s", reason, report)
        await notify(self.config,
                     f"Guiding abandoned for tonight ({reason}): the remainder "
                     f"is re-dispatched UNGUIDED ({report}).",
                     title="PhotonScript unguided fallback", priority=1, kind="story", fact="unguided-fallback")
        return ok

    def _planned_filters(self) -> list[str]:
        """PS-156: the filters in tonight's plan snapshot (runs/<night>_plan.json),
        else every filter."""
        try:
            from photonscript.scheduler.runs import runs_dir
            p = runs_dir(self.config) / f"{self.plan.get('night_of')}_plan.json"
            snap = json.loads(p.read_text(encoding="utf-8"))
            out = []
            for t in snap.get("targets") or []:
                for e in t.get("exposures") or []:
                    if e.get("filter") and e["filter"] not in out:
                        out.append(e["filter"])
            if out:
                return out
        except Exception:  # noqa: BLE001 - no snapshot yet
            pass
        return ["L", "R", "G", "B", "Ha", "OIII", "SII"]

    async def guide_fallback(self, reason: str, source: str = "") -> dict | None:
        """PS-156: PHD2 failed on a guided night (guard D7 / D8 or the
        watchdog). Once per night: record a run event (kind guide_fallback)
        and, by guide_fallback_mode, push what auto would do (alert) or run
        fallback_unguided (auto: the remainder unguided, subs capped per
        filter at the tracking-test length; it pushes itself). Stays
        unguided until dawn. Returns the record, None when skipped."""
        from photonscript.scheduler import guide_fallback as gf
        from photonscript.shared.night_events import events_path
        from photonscript.shared.phd2_store import append_jsonl, iso_z
        mode = gf.mode(self.config)
        night = self.plan.get("night_of")
        if mode == "off" or not night or self.state not in ("RUNNING", WATCH_STATE):
            return None
        if (self.guide_fallback_rec or {}).get("night") == night:
            return None                       # decided already tonight
        if not self._use_guiding() and self.state != WATCH_STATE:
            return None                       # nothing to fall back from
        lens = gf.lengths(self.config, self._planned_filters())
        plan = gf.plan_text(lens)
        why_not = None
        if mode == "alert":
            why_not = "guide_fallback_mode=alert: nothing switched"
        elif self.state == WATCH_STATE:
            why_not = "watching a sideloaded night: the armer cannot re-dispatch it"
        rec = {"night": night, "t": iso_z(datetime.utcnow()), "reason": reason,
               "source": source, "mode": mode, "acted": why_not is None,
               "lengths": {f: s for f, (s, _) in lens.items()}, "note": why_not}
        self.guide_fallback_rec = rec
        self._persist()
        if why_not is None:
            ok = await self.fallback_unguided(f"{reason}; subs capped: {plan}")
            rec["ok"] = ok
            if not ok:
                rec["note"] = f"fallback_unguided declined or failed ({self.detail})"
            self._persist()
        try:
            append_jsonl(events_path(self.config, night), {
                "t": rec["t"], "rig": "rc16", "src": "photonscript",
                "kind": "guide_fallback",
                "value": "unguided" if rec["acted"] else mode,
                "detail": reason, "note": rec.get("note"), "lengths": rec["lengths"]})
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-156 run event not written: %s", e)
        if why_not is not None:
            await notify(self.config,
                         f"PHD2 failed tonight ({reason}). The unguided fallback "
                         f"would run the rest of the night unguided at {plan}; "
                         f"{why_not}. Set guide_fallback_mode=auto (System page) "
                         "to let it, or re-arm unguided by hand.",
                         title="PhotonScript unguided fallback", priority=0, kind="act")
        logger.warning("PS-156 guide fallback (%s, %s): %s", mode, source, rec)
        return rec

    # -- PS-85: per-block guiding ------------------------------------------------

    def _live_block_decisions(self) -> dict:
        bd = getattr(self, "block_decisions", None) or {}
        if bd.get("night") != self.plan.get("night_of"):
            return {}
        out = {}
        for k, v in (bd.get("blocks") or {}).items():
            tgt, _, flt = k.rpartition("|")
            out[(tgt, flt)] = v
        return out

    def _apply_block_decisions(self, targets) -> None:
        """PS-85, in _dispatch: mode auto applies tonight's live decisions
        and history (blocks, or a whole target, become unguided at the
        proven sub length); mode observe only records what history would
        have done (once per block per night). Never fails a dispatch."""
        from photonscript.scheduler import guide_blocks as gb
        mode = gb.block_mode(self.config)
        if mode == "off":
            return
        night = self.plan.get("night_of") or ""
        try:
            live = self._live_block_decisions() if mode == "auto" else {}
            dec = gb.dispatch_decisions(self.config, night, targets, live=live)
            if not dec:
                return
            seen = gb.tonight_decisions(self.config, night)
            for (tgt, flt), d in dec.items():
                if d.get("source") != "history" or (tgt, flt) in seen:
                    continue
                s_, src = gb.fallback_exposure_s(self.config, flt)
                rec = gb.append(self.config, night, {
                    "event": "decision", "target": tgt, "filter": flt,
                    "decision": "unguided", "source": "history", "mode": mode,
                    "acted": mode == "auto", "reason": d.get("reason"),
                    "exposure_s": s_, "exposure_source": src})
                verb = ("planned unguided" if mode == "auto"
                        else "would be planned unguided (observe: still guided)")
                if getattr(self, "_block_alerts", None) is None:
                    self._block_alerts = []
                self._block_alerts.append((tgt, (
                    f"{tgt} {flt} {verb} at {s_:g} s: {rec['reason']}."
                    if s_ else f"{tgt} {flt} {verb}: {rec['reason']}.")))
            if mode == "auto":
                gb.apply_to_targets(self.config, targets, dec)
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-85 per-block guiding skipped: %s", e)

    async def _send_block_alerts(self) -> None:
        from photonscript.scheduler import guide_blocks as gb
        pending = list(getattr(self, "_block_alerts", None) or [])
        self._block_alerts = []
        night = self.plan.get("night_of") or ""
        for tgt, text in pending:
            try:
                await gb.alert_once(self.config, night, tgt, text)
            except Exception as e:  # noqa: BLE001
                logger.warning("PS-85 block alert failed: %s", e)

    async def block_unguided(self, target: str, filt: str, reason: str,
                             source: str = "live", evidence: dict | None = None) -> bool:
        """PS-85: no real guide star for this target's `filt` block. Records
        the decision and pushes once per target per night. Mode auto, a
        RUNNING guided night and under guide_block_max_redispatch: stop the
        sequence and the guider and re-dispatch the remainder with this block
        unguided at the proven sub length (companion untouched). Returns True
        only when it re-dispatched."""
        from photonscript.scheduler import guide_blocks as gb
        mode = gb.block_mode(self.config)
        night = self.plan.get("night_of") or ""
        if mode == "off" or not target or not filt:
            return False
        key = f"{target}|{filt}"
        bd = getattr(self, "block_decisions", None) or {}
        if bd.get("night") != night:
            bd = {"night": night, "blocks": {}, "redispatches": 0}
        if key in bd["blocks"]:
            return False                      # already unguided tonight
        planned = gb.planned_blocks(self.config, night)
        if planned is not None and (target, filt) not in planned:
            # e.g. the AF filter (L) between narrowband blocks: not a block
            logger.info("PS-85: %s %s is not a guided block tonight (%s)",
                        target, filt, reason)
            return False
        exp_s, src = gb.fallback_exposure_s(self.config, filt)
        rec = {"event": "decision", "target": target, "filter": filt,
               "decision": "unguided", "source": source, "mode": mode,
               "acted": False, "reason": reason, "exposure_s": exp_s,
               "exposure_source": src, "evidence": evidence or {}}
        length = f" at {exp_s:g} s ({src})" if exp_s else ""
        why_not = None
        if mode != "auto":
            why_not = "guide_block_mode=observe: nothing switched"
        elif self.state != "RUNNING":
            why_not = f"armer {self.state}, not RUNNING"
        elif not self._use_guiding():
            why_not = "night is unguided"
        elif bd.get("redispatches", 0) >= int(
                getattr(self.config, "guide_block_max_redispatch", 3) or 0):
            why_not = "re-dispatch limit reached tonight"
        if why_not:
            rec["note"] = why_not
            gb.append(self.config, night, rec)
            await gb.alert_once(self.config, night, target,
                                f"{target} {filt}: no real guide star ({reason}). "
                                f"Would run it unguided{length}; {why_not}.")
            return False
        bd["blocks"][key] = {"source": source, "reason": reason,
                             "t_utc": datetime.utcnow().isoformat() + "Z"}
        bd["redispatches"] = int(bd.get("redispatches", 0)) + 1
        self.block_decisions = bd
        self._persist()
        steps = []
        for label, nkey in (("stop", "sequence_stop"), ("guider stop", "guider_stop")):
            ok = await self._nina(nkey) is not None
            steps.append(f"{label} {'ok' if ok else 'FAILED'}")
        ok = await self._dispatch_and_start(companion=False, fail_state=None)
        steps.append(f"re-dispatch {'ok' if ok else 'FAILED'}")
        report = "; ".join(steps)
        rec.update(acted=True, note=report)
        gb.append(self.config, night, rec)
        self._set_state("RUNNING", f"{target} {filt} unguided ({reason}): {report}")
        logger.warning("PS-85 block %s %s unguided (%s): %s", target, filt, reason, report)
        await gb.alert_once(self.config, night, target,
                            f"{target} {filt}: no real guide star ({reason}). The "
                            f"rest is re-dispatched with {filt} unguided{length}, "
                            f"TPoint + ProTrack ({report}).")
        return ok

    # -- PS-90: guide-star gain / binning, pre-dusk ----------------------------

    async def _maybe_predusk_tune(self) -> None:
        """While ARMED and before the dispatch: write the PS-90 tuner's
        recommended guide gain / binning into PHD2's stored profile through
        the PS-89 writer (phd2_tuning.apply_predusk: phd2_audit_autofix,
        PHD2 closed, backup, verified registry names), then re-audit. Retried
        each tick only while PHD2 is running; one outcome per night. Never
        raises."""
        night = self.plan.get("night_of")
        if (not night or getattr(self, "_tune_night", None) == night
                or not self._use_guiding()):
            return
        try:
            from photonscript.scheduler import phd2_tuning
            res = await asyncio.to_thread(phd2_tuning.apply_predusk, self.config,
                                          str(self.state or ""))
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-90 pre-dusk tune failed: %s", e)
            self._tune_night = night
            return
        note = res.get("note")
        if "PHD2 is running" not in str(note or ""):
            self._tune_night = night
        if note != getattr(self, "_tune_note", None):
            self._tune_note = note
            logger.info("PS-90 pre-dusk tune: %s (written %s)", note, res.get("written"))
        if res.get("written"):
            from photonscript.scheduler import phd2_audit
            asyncio.create_task(phd2_audit.run_audit(self.config,
                                                     reason="PS-90 pre-dusk tune"))

    async def _story(self, what: str, now: datetime, safe=None) -> None:
        """PS-212 storyline hooks (scheduler/night_story.py): the evening
        plan heads-up, "imaging now", the debounced roof. Never raises."""
        try:
            from photonscript.scheduler import night_story as ns
            if what == "plan":
                await ns.maybe_plan_headsup(self, now)
            elif what == "imaging":
                await ns.maybe_imaging_now(self, now, safe=safe)
            elif what == "roof":
                await ns.roof_tick(self.config, safe, now, self.plan)
        except Exception as e:  # noqa: BLE001
            logger.warning("night story %s skipped: %s", what, e)

    async def _end_of_night(self, reason: str, extra=None) -> None:
        """PS-212: the end-of-night report, once per night, as soon as
        imaging is over. Never raises."""
        try:
            from photonscript.scheduler import night_story as ns
            night = (self.plan or {}).get("night_of")
            failed = (self.shutdown or {}).get("failed") or None
            if (not failed and night and "for good" not in reason
                    and ns.dawn_count_pending(self.config, night)):
                # flats v2 counts the dawn window ~10 min after this: the
                # report waits for it (at most END_WAIT_MAX_MIN)
                ns.defer_end(self.config, night, reason=reason, extra=extra)
                return
            await ns.end_of_night(
                self.config, night, reason=reason,
                plan=self.plan, extra=extra, shutdown_failed=failed)
        except Exception as e:  # noqa: BLE001
            logger.warning("end of night report skipped: %s", e)

    async def _run(self):
        try:
            while self.state in LIVE_STATES:
                await self._tick()
                await asyncio.sleep(TICK_SECONDS)
        except asyncio.CancelledError:
            pass

    async def _tick(self):
        now = datetime.utcnow()

        if self.state in ("RUNNING", WATCH_STATE):
            self._ledger_hourly(now)

        if self.state == WATCH_STATE:
            await self._watch_tick(now)   # PS-136: observe, never dispatch
            return

        if self.state in ("RUNNING", "PAUSED_UNSAFE"):
            # 2026-10-28: TheSky's refraction temperature from the focuser
            # probe (rate limited, background task, never while slewing)
            from photonscript.scheduler import thesky_temp_sync
            thesky_temp_sync.armer_tick(self, now)

        if self.state == "ARMED":
            preconfig = datetime.fromisoformat(
                self.plan["preconfig_utc"].rstrip("Z"))
            if (preconfig - timedelta(minutes=self.HOTPIX_LEAD_MIN) <= now < preconfig
                    and self._hotpix_tried != self.plan.get("night_of")):
                # PS-91: roof closed before dusk = dark guide frames
                if await self._is_safe() is False:
                    await self._maybe_hotpix_map(now, "pre-dusk, roof closed")
            if now < preconfig:
                await self._maybe_predusk_tune()
            if preconfig - timedelta(minutes=60) <= now < preconfig:
                await self._apps_alert("Pre-config in 60 min")   # PS-170
            if now < preconfig:
                await self._refresh_plan_if_goals_changed(now)
            await self._story("plan", now)   # PS-212: evening plan heads-up
            if now >= preconfig and self._mount_hold_until:   # PS-322
                if now >= self._dawn():
                    self._set_state("ERROR", "The mount never connected: nothing was "
                                             "imaged tonight")
                    return
                if now < self._mount_hold_until:
                    return
            if now >= preconfig:
                self._ledger("pre-config")
                await self._focuser_guard_preconfig(now)
                if await self._dispatch_and_start():
                    self._set_state("RUNNING",
                                    "Sequence started — cooling, imaging at dark")
                    await notify(self.config,
                                 "Sequence dispatched and started. Cooling now; "
                                 "imaging begins at astro dark.",
                                 title="PhotonScript running", kind="info")

        elif self.state == "RUNNING":
            if now >= self._dawn() + timedelta(minutes=30):
                due = self._shutdown_due_at()
                reason = "dawn"
                if now < due:
                    # Dawn flat window (PS-36): hold the shutdown so both rigs
                    # can shoot flats, unless the roof is closed (no flats
                    # possible: shut down now, as before).
                    safe = await self._is_safe()
                    if safe is not False:
                        hold = (f"Dawn flat window: shutdown held until "
                                f"{due:%H:%M}Z")
                        if self.detail != hold:
                            self._set_state("RUNNING", hold)
                        return
                    reason = "dawn: unsafe, no flats possible"
                self._set_state("COMPLETE", "Night over — running dawn shutdown")
                report = await self.dawn_shutdown(reason=reason)
                self._set_state("COMPLETE", f"Dawn shutdown: {report}")
                await self._notify_complete(
                    f"Night complete: dawn shutdown ran ({reason}; "
                    f"{report}). Cooler check in 5 min; morning report at 9.",
                    reason=reason)
                return
            safe = await self._is_safe()
            self._record_safety(safe, now)
            eff = await self._effective_safe(safe, now)   # dropout grace
            await self._watch_safety_monitor(now, safe)
            await self._story("roof", now, safe)   # PS-212
            if eff is False:
                # The sequence's own night loop should leave SAFE_LOOP, park
                # and hold via WaitUntilSafe. PS-77: the armer no longer takes
                # that on faith; after unsafe_stop_grace_s it checks NINA's
                # tree and stops the sequence itself if imaging carried on.
                # A real unsafe read (safe is False) lands here on the first
                # tick; an unreadable monitor only past the dropout grace.
                self._unsafe_since = now
                self._safe_since = None
                self._unsafe_check_done = False
                self._unsafe_tree_misses = 0
                if safe is False:
                    await self._crosscheck_unsafe(now)   # PS-1, observe only
                grace = int(getattr(self.config, "unsafe_stop_grace_s", 120))
                why = ("Unsafe" if safe is False else
                       "Safety monitor unreadable past the dropout grace")
                self._set_state("PAUSED_UNSAFE",
                                f"{why} at {now:%H:%M}Z: NINA night loop "
                                "should park and wait for safe")
                await notify(self.config,
                             ("PAUSED: unsafe. " if safe is False else
                              "PAUSED: safety monitor unreadable past the "
                              "dropout grace, treated as unsafe. ")
                             + "NINA's night loop should stop "
                             "imaging, park and wait; the armer checks in "
                             f"{grace} s and stops the sequence itself if it "
                             "is still imaging. Auto-resumes when safe.",
                             title="PhotonScript paused", priority=1, kind="info")
            else:
                # Imaging (or looping to safe) — verify guiding actually runs,
                # and that the cooler is actually holding setpoint (nanny).
                await self._story("imaging", now, safe)   # PS-212
                await self._maybe_warn_not_guiding(now)
                await self._unguided_guard("watch")   # 2026-10-13
                await self._reconcile_cooler(now)
                from photonscript.scheduler import mount_link   # PS-322
                await mount_link.watch(self.config, self, self._mount_lost, now=now)
                if self.state != "RUNNING":
                    return
                from photonscript.scheduler import stuck_loop   # 2026-10-15
                stuck_loop.armer_tick(self, now)

        elif self.state == PAUSE_STATE:
            await self._paused_tick(now)   # PS-64

        elif self.state == "PAUSED_UNSAFE":
            if (now >= self._dawn() + timedelta(minutes=30)
                    and await self._dawn_flats_hold_paused(now)):
                return
            if now >= self._dawn() + timedelta(minutes=30):
                # Do NOT assume the night loop exited: unsafe-at-dawn leaves
                # NINA wedged in WaitUntilSafe and the End area never runs.
                self._set_state("COMPLETE",
                                "Dawn while paused — running dawn shutdown")
                report = await self.dawn_shutdown(reason="dawn while paused")
                self._set_state("COMPLETE", f"Dawn shutdown: {report}")
                await self._notify_complete(
                    "Night ended while paused: dawn shutdown "
                    f"stopped the night loop and shut down: {report}",
                    reason="dawn while paused")
                return
            safe = await self._is_safe()
            self._record_safety(safe, now)
            eff = await self._effective_safe(safe, now)   # dropout grace
            await self._story("roof", now, safe)   # PS-212
            if safe is not True:
                from photonscript.scheduler.night_story import roof_closed_for_good
                if roof_closed_for_good(self.plan, now, eff):
                    # PS-212: closed with no resume possible before dawn:
                    # imaging is over, report now (not at the dawn shutdown)
                    await self._end_of_night("roof closed for good")
            if safe is True:
                if self._unsafe_stopped:
                    await self._resume_after_safety_stop(now)
                    return
                remaining = (self._dawn() - now).total_seconds() / 3600
                self._unsafe_since = self._safe_since = None
                self._set_state("RUNNING", "Safe again — night loop resuming")
                await notify(self.config,
                             f"RESUMED: safe again, {remaining:.1f}h of dark "
                             "left. NINA night loop re-entering targets.",
                             title="PhotonScript resumed", kind="info")
            else:
                self._safe_since = None  # the confirm window restarts
                if eff is False:   # unsafe, or unreadable past the grace
                    if self._unsafe_since is None:  # e.g. restored mid-pause
                        self._unsafe_since = now
                    await self._maybe_stop_stuck_imaging(now)
                    # PS-91: opportunistic map refresh while the roof is shut
                    # (a reported unsafe only: a dropout says nothing of it)
                    if safe is False:
                        await self._maybe_hotpix_map(now, "paused unsafe")


# -- PS-136 helpers -------------------------------------------------------------

def _nina_item_status(state, norm_name: str) -> str | None:
    """PS-152: the Status (upper case) of the first item in a ninaAPI
    sequence tree whose _norm_item name is norm_name, else None."""
    from photonscript.scheduler.sideload import _state_payload
    found: list[str] = []

    def walk(n):
        if found:
            return
        if isinstance(n, list):
            for x in n:
                walk(x)
            return
        if not isinstance(n, dict):
            return
        if _norm_item(n.get("Name")) == norm_name:
            found.append(str(n.get("Status", "")).upper())
            return
        for key in ("Items", "Conditions", "Triggers"):
            v = n.get(key)
            walk(v.get("$values") if isinstance(v, dict) else v)

    walk(_state_payload(state))
    return found[0] if found else None


def _nina_recipe_ran(state, norm_name: str, norm_prefix: str) -> bool:
    """PS-183: True when NINA's sequence tree shows the recipe began: any
    item inside the container named norm_name is RUNNING or FINISHED, or any
    item anywhere whose name starts with norm_prefix (the TPoint point
    containers) is FINISHED. Needed because a stopped NINA run puts an
    interrupted item back to CREATED while finished ones stay FINISHED."""
    from photonscript.scheduler.sideload import _state_payload
    hit: list[bool] = []

    def kids(n):
        out = []
        for key in ("Items", "Conditions", "Triggers"):
            v = n.get(key)
            v = v.get("$values") if isinstance(v, dict) else v
            if isinstance(v, list):
                out += v
        return out

    def walk(n, inside: bool):
        if hit:
            return
        if isinstance(n, list):
            for x in n:
                walk(x, inside)
            return
        if not isinstance(n, dict):
            return
        name = _norm_item(n.get("Name"))
        status = str(n.get("Status", "")).upper()
        if inside and status in ("RUNNING", "FINISHED"):
            hit.append(True)
            return
        if norm_prefix and name.startswith(norm_prefix) and status == "FINISHED":
            hit.append(True)
            return
        for x in kids(n):
            walk(x, inside or (bool(norm_name) and name == norm_name))

    walk(_state_payload(state), False)
    return bool(hit)


def _norm_item(name) -> str:
    """A NINA item name for matching: ninaAPI's '_Container' suffix off,
    whitespace collapsed, lower case."""
    s = str(name or "")
    if s.endswith("_Container"):
        s = s[: -len("_Container")]
    return " ".join(s.split()).lower()


def guided_targets(seq) -> list[str]:
    """Names of the DeepSkyObjectContainers in a NINA sequence that carry a
    StartGuiding instruction somewhere inside (document order)."""
    out: list[str] = []

    def has_guiding(n) -> bool:
        if isinstance(n, dict):
            if "StartGuiding" in str(n.get("$type") or ""):
                return True
            return any(has_guiding(v) for v in n.values())
        if isinstance(n, list):
            return any(has_guiding(x) for x in n)
        return False

    def walk(n):
        if isinstance(n, dict):
            if "DeepSkyObjectContainer" in str(n.get("$type") or ""):
                if has_guiding(n) and str(n.get("Name")) not in out:
                    out.append(str(n.get("Name")))
                return
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for x in n:
                walk(x)

    walk(seq)
    return out


def guided_targets_from_file(path) -> list[str] | None:
    """guided_targets() of a saved sequence file (the PS-123 sideload copy);
    None when there is no file or it cannot be read."""
    if not path:
        return None
    try:
        return guided_targets(json.loads(Path(path).read_text(encoding="utf-8")))
    except Exception as e:  # noqa: BLE001
        logger.warning("watch: sequence file %s not read: %s", path, e)
        return None


def watch_plan(config, now: datetime | None = None) -> dict:
    """The watched night's times only (no targets): the noon-to-noon night
    `now` belongs to, so a watch started after midnight still gets the dawn
    ahead. Same keys the dawn-shutdown timing reads (PS-36)."""
    from photonscript.shared.astronomy import get_twilight_times
    from photonscript.shared.phd2_store import night_of
    now = now or datetime.utcnow()
    night = night_of(config, now)
    base = datetime.strptime(night, "%Y-%m-%d")
    obs = config.get_observatory()
    tw = get_twilight_times(obs, base)
    dusk, dawn = tw.get("astro_dark_start"), tw.get("astro_dark_end")
    if not dusk or not dawn:
        return {"error": "Could not compute darkness window"}
    naut = rise = None
    try:
        from photonscript.scheduler.night_plan import compute_night_times
        tw_all = compute_night_times(obs, base)
        naut, rise = tw_all.get("naut_dawn"), tw_all.get("sunrise")
    except Exception as e:  # noqa: BLE001
        logger.warning("watch plan: twilight lookup failed: %s", e)
    z = lambda dt: dt.isoformat() + "Z" if dt else None  # noqa: E731
    return {"night_of": night, "preconfig_utc": None, "dusk_utc": z(dusk),
            "dawn_utc": z(dawn), "naut_dawn_utc": z(naut), "sunrise_utc": z(rise),
            "dark_hours": round((dawn - dusk).total_seconds() / 3600, 1),
            "targets": [], "watch": True}


async def run_watch_detector(get_config, get_armer,
                             tick_seconds: int = WATCH_DETECT_SECONDS) -> None:
    """PS-136 background loop: while the armer is idle, adopt tonight's RC16
    sideload once NINA #1 runs it (Armer.maybe_adopt; config
    watch_sideload_auto). Read-only until it adopts. Never raises."""
    while True:
        try:
            if getattr(get_config(), "watch_sideload_auto", True):
                await get_armer().maybe_adopt()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("watch detector tick failed: %s", e)
        await asyncio.sleep(tick_seconds)


def armer_guided_now(config) -> bool:
    """PS-66: True when a night is armed (ARMED / RUNNING / PAUSED_UNSAFE)
    and it is guided. Asks the scheduler's armer when it runs in this
    process, else reads its persisted armer_state.json (any run mode), where
    an unset override means config.guided_default. False when nothing is
    armed or the state is unreadable."""
    import sys
    app_mod = sys.modules.get("photonscript.scheduler.app")
    armer = getattr(app_mod, "_armer", None) if app_mod else None
    if armer is not None:
        try:
            return armer.state in ACTIVE_STATES and bool(armer._use_guiding())
        except Exception:  # noqa: BLE001
            return False
    p = Path(getattr(config, "data_dir", ".")) / "armer_state.json"
    try:
        saved = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - no file / unreadable = not armed
        return False
    if saved.get("state") not in ACTIVE_STATES:
        return False
    mode = norm_guiding_mode(saved.get("guiding_override"))
    if mode is not None:
        return mode == "guided"
    return bool(getattr(config, "guided_default", True))


async def request_recalibration(config, reason: str) -> bool:
    """PS-93: ask the scheduler's armer (same process in `start --mode
    full`) for a mid-night recalibration re-dispatch (Armer.recalibrate).
    False when no armer runs here or it declines."""
    import sys
    app_mod = sys.modules.get("photonscript.scheduler.app")
    armer = getattr(app_mod, "_armer", None) if app_mod else None
    if armer is None:
        logger.warning("recalibration requested (%s) but no armer in this "
                       "process", reason)
        return False
    try:
        return await armer.recalibrate(reason)
    except Exception as e:  # noqa: BLE001
        logger.warning("recalibration re-dispatch failed: %s", e)
        return False


async def request_block_unguided(config, target: str, filt: str, reason: str,
                                 source: str = "live",
                                 evidence: dict | None = None) -> bool:
    """PS-85: ask the scheduler's armer (same process in `start --mode
    full`) to run this target's `filt` block unguided (Armer.block_unguided).
    Without an armer here the decision is still recorded and pushed once per
    target per night, and False is returned."""
    import sys
    app_mod = sys.modules.get("photonscript.scheduler.app")
    armer = getattr(app_mod, "_armer", None) if app_mod else None
    if armer is not None:
        try:
            return await armer.block_unguided(target, filt, reason, source=source,
                                              evidence=evidence)
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-85 block decision failed: %s", e)
            return False
    from photonscript.scheduler import guide_blocks as gb
    from photonscript.shared import phd2_store
    if gb.block_mode(config) == "off":
        return False
    night = phd2_store.night_of(config)
    s_, src = gb.fallback_exposure_s(config, filt)
    gb.append(config, night, {"event": "decision", "target": target, "filter": filt,
                              "decision": "unguided", "source": source,
                              "mode": gb.block_mode(config), "acted": False,
                              "reason": reason, "exposure_s": s_,
                              "exposure_source": src, "evidence": evidence or {},
                              "note": "no armer in this process"})
    await gb.alert_once(config, night, target,
                        f"{target} {filt}: no real guide star ({reason}). Would run "
                        f"it unguided; no armer in this process.")
    return False


async def request_guide_fallback(config, reason: str, source: str = "") -> dict | None:
    """PS-156: hand a PHD2 failure (guard D7 / D8) to the scheduler's armer
    (same process in `start --mode full`). None when no armer runs here or
    it skipped (mode off, not a guided night, decided already tonight)."""
    import sys
    app_mod = sys.modules.get("photonscript.scheduler.app")
    armer = getattr(app_mod, "_armer", None) if app_mod else None
    if armer is None:
        logger.warning("guide fallback requested (%s) but no armer in this "
                       "process", reason)
        return None
    try:
        return await armer.guide_fallback(reason, source=source)
    except Exception as e:  # noqa: BLE001
        logger.warning("guide fallback failed: %s", e)
        return None


async def request_fallback_unguided(config, reason: str) -> bool:
    """PS-91 / PS-92: ask the scheduler's armer (same process in `start
    --mode full`) to switch the rest of the night to unguided. Callers only
    reach this when guard_on_fail / selftest_on_fail is "unguided"; both
    default to "alert" until PS-85. False when no armer runs here."""
    import sys
    app_mod = sys.modules.get("photonscript.scheduler.app")
    armer = getattr(app_mod, "_armer", None) if app_mod else None
    if armer is None:
        logger.warning("unguided fallback requested (%s) but no armer in this "
                       "process", reason)
        return False
    try:
        return await armer.fallback_unguided(reason)
    except Exception as e:  # noqa: BLE001
        logger.warning("unguided fallback failed: %s", e)
        return False
