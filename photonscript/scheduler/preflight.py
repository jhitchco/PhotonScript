"""Preflight — automated daytime system test.

Runs the full pre-session checklist so problems surface in the afternoon,
not at 10 PM: config, directories (created if missing), NINA API, camera,
PHD2, safety monitor, sequence generation + lint round-trip, star-extraction
library, Pushover, and disk space.

Each check returns: name, status (pass | warn | fail), detail.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
from datetime import datetime
from pathlib import Path

import httpx


def _check(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


PREFLIGHT_DEC_DEG = 40.0   # high enough to clear the 30 deg floor at transit


def preflight_target_radec(config, now: datetime | None = None) -> tuple:
    """(ra_hours, dec_degrees) of the preflight's synthetic target: RA =
    the local sidereal time at the middle of tonight's dark window, Dec
    +40, so it transits mid-night and is up whatever the season (2026-10-25:
    a fixed M51 position, RA 13.5 h, was not up at night in late October).
    Falls back to the sidereal time now when the twilight is unavailable."""
    from astropy import units as u
    from astropy.time import Time
    from photonscript.shared.astronomy import get_twilight_times
    from photonscript.shared.localtime import night_base_date
    now = now or datetime.utcnow()
    obs = config.get_observatory()
    when = now
    try:
        base = night_base_date(config, now)
        tw = get_twilight_times(obs, base)
        if tw.get("astro_dark_end") and tw["astro_dark_end"] < now:
            from datetime import timedelta
            tw = get_twilight_times(obs, base + timedelta(days=1))
        d0, d1 = tw.get("astro_dark_start"), tw.get("astro_dark_end")
        if d0 and d1 and d1 > d0:
            when = d0 + (d1 - d0) / 2
    except Exception:  # noqa: BLE001
        when = now
    lst = Time(when).sidereal_time("apparent", longitude=obs.longitude * u.deg)
    return round(float(lst.hour) % 24.0, 3), PREFLIGHT_DEC_DEG


def sequence_check(config, now: datetime | None = None) -> dict:
    """Check 5: generate a sequence for a synthetic target and lint it.
    The target is up tonight (preflight_target_radec) and shoots L and Ha:
    a bright moon defers broadband all night (moon.broadband_deferred) and
    the generator then drops an L-only target, so the lint saw no target
    ("No DeepSkyObjectContainer targets found", "No MeridianFlipTrigger
    found") and the auto-arm pushed a false "preflight FAILED" (2026-10-25,
    100% moon). Narrowband is never moon-deferred."""
    try:
        from photonscript.shared.models import (ExposurePlan, FilterType,
                                                NinaSequenceTarget)
        from photonscript.scheduler.nina_sequence import build_sequence_for_night
        from photonscript.scheduler.nina_sequence_json import generate_nina_json
        from photonscript.scheduler.sequence_lint import lint

        ra, dec = preflight_target_radec(config, now)
        target = NinaSequenceTarget(
            name="PreflightTest", ra_hours=ra, dec_degrees=dec,
            exposures=[ExposurePlan(filter_type=f, exposure_seconds=180, count=5,
                                    gain=config.default_gain,
                                    offset=config.default_offset)
                       for f in (FilterType.LUMINANCE, FilterType.HA)],
        )
        seq = build_sequence_for_night("PreflightTest", [target])
        result = lint(json.loads(generate_nina_json(seq)))
        if result.ok:
            return _check("Sequence generate + lint", "pass",
                          "Round-trip clean: generator output passes all AARO "
                          f"rules (test target RA {ra:.2f} h, Dec +{dec:.0f})")
        errs = "; ".join(f.detail for f in result.findings if f.level == "ERROR")
        return _check("Sequence generate + lint", "fail", errs)
    except Exception as e:  # noqa: BLE001
        return _check("Sequence generate + lint", "fail", repr(e))


def _audit_check(config) -> dict:
    """PS-89: the last PHD2 settings audit (at arm, a PHD2 change or a
    refresh), read from disk; a WARN, never a no-go (PHD2 is optional)."""
    try:
        from photonscript.scheduler.phd2_audit import fails, load_latest
        a = load_latest(config)
    except Exception as e:  # noqa: BLE001
        return _check("PHD2 settings audit", "warn", f"unreadable: {e}")
    if not a:
        return _check("PHD2 settings audit", "warn",
                      "no audit yet: GET /api/phd2/audit?refresh=1 or arm guided")
    c = a.get("counts") or {}
    bad = "; ".join(f"{r['label']} {r['current']}" for r in fails(a)[:3])
    detail = (f"PHD2 settings at {a.get('reason')} ({a.get('t_utc')}): "
              f"{c.get('fail', 0)} fail, {c.get('warn', 0)} warn"
              + (f" ({bad})" if bad else ""))
    return _check("PHD2 settings audit",
                  "pass" if not c.get("fail") and not c.get("warn") else "warn", detail)


async def _nina_get(config, endpoint: str, timeout=5) -> dict:
    url = config.nina_base_url.rstrip("/") + endpoint
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.get(url)
        r.raise_for_status()
        return r.json()


async def _nina_connect(config, device: str, timeout=20) -> str:
    """Actively tell NINA to connect a device. Returns '' on success, else an
    error string. (NINA's connect endpoints are GET.)"""
    endpoint = f"/equipment/{device}/connect"
    if device == "safetymonitor":
        # Name the rig's own monitor when pinned, so a connect can never land
        # on another chooser entry (each NINA has its own safety driver).
        pin = (getattr(config, "safety_monitor_device_id", "") or "").strip()
        if pin:
            from urllib.parse import quote
            endpoint += f"?to={quote(pin, safe='')}"
    try:
        await _nina_get(config, endpoint, timeout=timeout)
        return ""
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}"


async def _connected(config, device: str, timeout=8):
    """Return (connected: bool, payload: dict, err: str) for a device."""
    try:
        info = await _nina_get(config, f"/equipment/{device}/info", timeout=timeout)
        payload = info.get("Response", info)
        return bool(payload.get("Connected", False)), payload, ""
    except Exception as e:  # noqa: BLE001
        return False, {}, f"{type(e).__name__}: {e}"


async def _ensure_connected(config, device: str, attempts: int = 3, armer=None):
    """Read state; if disconnected, actively connect and re-read. Returns
    (connected, payload, detail) where detail carries the last error seen.

    PS-238: a disconnected MOUNT is not connected while TheSky reads it
    parked or the roof reads unsafe and no night runs (the Bisque driver's
    UnparkOnConnect would unpark it): (False, payload, "skipped (mount
    parked by day)" / "skipped (roof unsafe)"). armer: the caller's armer
    (None = the service's). The night sequence's own connect is not this."""
    connected, payload, err = await _connected(config, device)
    if connected:
        return True, payload, ""
    if device == "mount":
        from photonscript.scheduler import unpark_guard
        why = await unpark_guard.connect_skip_reason(config, armer)
        if why:
            return False, payload, unpark_guard.skipped(why)
    for _ in range(attempts):
        err = await _nina_connect(config, device) or err
        await asyncio.sleep(3)
        connected, payload, read_err = await _connected(config, device)
        if connected:
            return True, payload, ""
        err = read_err or err
    return False, payload, err


def _apps_check(config) -> dict:
    """PS-170: are NINA #1 / #2 (and PHD2 on a guided night) running? FAIL
    only with app_lifecycle_enabled, on an armed day, after the daily
    launch time; otherwise WARN."""
    try:
        from photonscript.scheduler import app_lifecycle as al
        import sys
        state = ""
        app_mod = sys.modules.get("photonscript.scheduler.app")
        if app_mod is not None:   # in the service (the CLI has no armer)
            try:
                state = str(getattr(app_mod.get_armer(), "state", "") or "")
            except Exception:  # noqa: BLE001
                state = ""
        now = datetime.utcnow()
        return al.preflight_check(config, al.probe(config), now,
                                  armed_day=al.armed_day(config, state),
                                  guided=al.guided_by_default(config))
    except Exception as e:  # noqa: BLE001
        return _check("Observatory apps running", "warn", f"unreadable: {e}")


def _nina_save_paths(config) -> dict:
    """{rig: NINA profile image save path} for every rig ("" unreadable)."""
    out = {}
    try:
        from photonscript.scheduler.frame_check import nina_save_path
        from photonscript.shared.rigs import rig_ids
        for rig in rig_ids(config):
            out[rig] = nina_save_path(config, rig)
    except Exception:  # noqa: BLE001
        pass
    return out


def save_roots_check(config, nina_paths: dict | None = None) -> dict:
    """PS-237: every image save root (ours from config, NINA's from its
    active profile) must be absolute, "~"-free and outside the checkout.
    A refused one fails the preflight; nothing is created for it."""
    from photonscript.shared.paths import image_root_problems, save_root_problem
    bad = [f"{k}: {why}" for k, why in image_root_problems(config).items()]
    for rig, path in (nina_paths or {}).items():
        why = save_root_problem(path) if path else None
        if why:
            bad.append(f"NINA ({rig}) profile image path: {why}")
    if bad:
        return _check("Image save roots", "fail", "; ".join(bad))
    return _check("Image save roots", "pass",
                  "absolute, no ~, outside the checkout")


async def _focuser_check(config) -> dict | None:
    """PS-326: both NINAs on the same focuser = fail (warn in warn mode).
    None with one rig or the check off; not readable = warn, never a no-go."""
    from photonscript.scheduler import focuser_shared
    rec = await focuser_shared.check(config, connect=True)
    if rec is None:
        return None
    status = {"ok": "pass", "block": "fail"}.get(rec["level"], "warn")
    line = rec["line"][0].upper() + rec["line"][1:]
    return _check("Separate focusers", status,
                  line + (f". Fix: {rec['fix']}" if rec["fix"] else ""))


async def run_preflight(config, test_push: bool = True) -> dict:
    """Run all checks. Returns {'ran_at', 'summary', 'checks': [...]}.
    test_push=False skips the Pushover test message (PS-170 daily launch)."""
    checks: list[dict] = []

    # 1. Config file -------------------------------------------------------
    env = Path.cwd() / ".env"
    if env.exists():
        checks.append(_check("Config (.env)", "pass", f"Loaded from {env}"))
    else:
        checks.append(_check("Config (.env)", "warn",
                             "No .env found — running on built-in defaults"))

    # 2. Directories — create the ones we own, verify the ones NINA owns ---
    from photonscript.librarian.agent import local_base_dir  # "~" expanded
    from photonscript.shared.paths import save_root_problem
    created, missing = [], []
    ours = {
        "data dir": Path(config.data_dir),
        "sequences": Path.cwd() / "sequences",
        "sequences/archive": Path.cwd() / "sequences" / "archive",
    }
    # PS-237: the legacy per-sub copy's folder only when that copy is on,
    # and never a refused root (the stacking output is made by a stack)
    if getattr(config, "librarian_legacy_transfer", False):
        local = local_base_dir(config.local_image_dir)
        if not save_root_problem(str(local)):
            ours["local images"] = local
    for label, p in ours.items():
        if not p.exists():
            try:
                p.mkdir(parents=True, exist_ok=True)
                created.append(label)
            except OSError as e:
                missing.append(f"{label} ({e})")
    detail = "All present"
    if created:
        detail = f"Created: {', '.join(created)}"
    if missing:
        checks.append(_check("Working directories", "fail",
                             f"Could not create: {'; '.join(missing)}"))
    else:
        checks.append(_check("Working directories", "pass", detail))

    checks.append(save_roots_check(
        config, await asyncio.to_thread(_nina_save_paths, config)))

    watch = Path(config.image_watch_dir)
    if watch.exists():
        checks.append(_check("NINA image directory", "pass", str(watch)))
    else:
        checks.append(_check("NINA image directory", "warn",
                             f"{watch} does not exist yet — NINA creates it on "
                             "first capture, or fix PS_IMAGE_WATCH_DIR"))

    logs = Path(config.nina_logs_dir) if hasattr(config, "nina_logs_dir") else None
    if logs and logs.exists():
        checks.append(_check("NINA logs directory", "pass", str(logs)))
    elif logs:
        checks.append(_check("NINA logs directory", "warn",
                             f"{logs} not found — daily report needs it"))

    # 3. NINA Advanced API + equipment -------------------------------------
    # Preflight is active, not passive: if a device is disconnected it TRIES to
    # connect it (rather than just reporting "not connected"), then reports the
    # real result. This is also the "connect everything" step for a restart.
    api_ok = False
    try:
        connected, payload, _ = await _ensure_connected(config, "camera")
        api_ok = True
        temp = payload.get("Temperature")
        if connected:
            checks.append(_check("NINA API + camera", "pass",
                                 f"Camera connected, sensor {temp}°C"))
        else:
            checks.append(_check("NINA API + camera", "warn",
                                 "API reachable but camera would not connect "
                                 "(tried auto-connect)"))
    except Exception as e:  # noqa: BLE001
        checks.append(_check("NINA API + camera", "fail",
                             f"{config.nina_base_url} unreachable ({type(e).__name__}) "
                             "— is NINA running with the Advanced API plugin enabled?"))

    if api_ok:
        connected, payload, err = await _ensure_connected(config, "mount")
        if connected:
            checks.append(_check("Mount", "pass",
                                 f"Connected, tracking={payload.get('TrackingEnabled', payload.get('Tracking', '?'))}"))
        elif str(err or "").startswith("skipped ("):
            # PS-238: left disconnected on purpose (no night runs); the
            # night sequence connects and unparks it once safe
            checks.append(_check("Mount", "pass",
                                 f"Not connected on purpose: {err[9:-1]} (PS-238: the "
                                 "Bisque driver would unpark it; the night sequence "
                                 "connects it)"))
        else:
            checks.append(_check("Mount", "warn",
                                 f"Would not connect (tried auto-connect)"
                                 + (f" — {err}" if err else "")))

        # Safety monitor — the one that bit us. Actively connect + retry, and
        # on failure surface the REAL error (e.g. the AARO Alpaca device at
        # 192.168.1.8:12345 timing out), not a generic "not connected".
        connected, payload, err = await _ensure_connected(config, "safetymonitor")
        if connected:
            state = "SAFE" if payload.get("IsSafe", False) else "UNSAFE"
            checks.append(_check("Safety monitor", "pass",
                                 f"Connected, currently {state} "
                                 "(UNSAFE in daytime is correct)"))
        else:
            checks.append(_check(
                "Safety monitor", "fail",
                "Could not connect after auto-connect retries — "
                f"{err or 'unknown error'}. Sequences would image through "
                "weather. If this is an Alpaca timeout, the AARO safety device "
                "may be slow/down or NINA's Alpaca client timeout is too short."))

    shared = await _focuser_check(config)   # PS-326
    if shared:
        checks.append(shared)

    # 4. PHD2 (optional — unguided is the default) --------------------------
    from photonscript.shared.guider import guider_app, label, uses_phd2
    if not uses_phd2(config):   # PS-296: another guide program, no PHD2
        checks.append(_check("Guide program", "pass",
                             f"guider_app {guider_app(config)} ({label(config)}): "
                             "PHD2 checks off; guiding goes through NINA #1's guider"))
    else:
        try:
            with socket.create_connection((config.phd2_host, config.phd2_port), timeout=3):
                checks.append(_check("PHD2 event server", "pass",
                                     f"Listening on {config.phd2_host}:{config.phd2_port}"))
        except OSError:
            checks.append(_check("PHD2 event server", "warn",
                                 "Not reachable — fine for unguided runs"))
        checks.append(_audit_check(config))   # PS-89
    checks.append(await asyncio.to_thread(_apps_check, config))   # PS-170

    # 5. Sequence generation + lint round-trip ------------------------------
    checks.append(sequence_check(config))

    # 6. Star extraction library --------------------------------------------
    try:
        try:
            import sep  # noqa: F401
        except ImportError:
            import sep_pjw  # noqa: F401
        checks.append(_check("Star extraction (sep)", "pass",
                             "Full QA available (eccentricity + collimation watch)"))
    except ImportError:
        checks.append(_check("Star extraction (sep)", "warn",
                             "sep not installed — scipy fallback active; "
                             "eccentricity and corner-spread QA disabled"))

    # 7. Pushover ------------------------------------------------------------
    if not test_push and getattr(config, "pushover_user_key", ""):
        checks.append(_check("Pushover", "pass",
                             "Keys set; test message skipped (push=0)"))
    elif getattr(config, "pushover_user_key", "") and getattr(config, "pushover_api_token", ""):
        try:
            from photonscript.shared.pushover import notify
            ok = await notify(config, "Preflight test notification — all good if "
                              "you can read this.", title="PhotonScript preflight", kind="act", safety=True)
            checks.append(_check("Pushover", "pass" if ok else "fail",
                                 "Test notification sent — check your phone"
                                 if ok else "Send failed — check keys"))
        except Exception as e:  # noqa: BLE001
            checks.append(_check("Pushover", "fail", repr(e)))
    else:
        checks.append(_check("Pushover", "warn",
                             "Keys not set — nanny alerts will only go to the log"))

    # 8. Disk space -----------------------------------------------------------
    try:
        anchor = watch if watch.exists() else Path.cwd()
        free_gb = shutil.disk_usage(anchor).free / 1e9
        status = "pass" if free_gb > 50 else ("warn" if free_gb > 15 else "fail")
        checks.append(_check("Disk space", status,
                             f"{free_gb:.0f} GB free on image drive"))
    except OSError as e:
        checks.append(_check("Disk space", "warn", repr(e)))

    counts = {s: sum(1 for c in checks if c["status"] == s)
              for s in ("pass", "warn", "fail")}
    return {
        "ran_at": datetime.utcnow().isoformat() + "Z",
        "summary": counts,
        "go": counts["fail"] == 0,
        "checks": checks,
    }
