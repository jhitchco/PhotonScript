"""PS-296: which guide program NINA #1 drives (2026-12-04).

PhotonScript grew up on PHD2: its JSON-RPC client, settings audit, pulse
self-test, calibration manager, dark library, tuner, guard, log analysis
and the guided readiness list all talk to PHD2. Jeremy moved off PHD2
(guide-star losses on the OAG at 3248 mm; PS-295 tries MetaGuide). The
config key guider_app says which program NINA's guider is:

    phd2       (default) everything as before
    metaguide  NINA #1's guider is MetaGuide: no PHD2 connection, launch,
               audit, self-test or calibration slot; the per-sub guide state
               and RMS come from NINA's own guider (ninaAPI
               /equipment/guider/info); the guided readiness gate is the
               commissioning test with this guider
    none       no guide program at all (unguided only)

NINA's StartGuiding / StopGuiding / Dither and the armer's guiding watchdog
already go through NINA, so they work with any guider NINA supports.
"""
from __future__ import annotations

import math

APPS = ("phd2", "metaguide", "none")
DEFAULT = "phd2"
LABELS = {"phd2": "PHD2", "metaguide": "MetaGuide", "none": "no guider"}


def guider_app(cfg) -> str:
    """phd2 | metaguide | none (anything else reads as the default)."""
    v = "".join(ch for ch in str(getattr(cfg, "guider_app", DEFAULT) or DEFAULT).lower()
                if ch.isalnum())
    return v if v in APPS else DEFAULT


def uses_phd2(cfg) -> bool:
    return guider_app(cfg) == "phd2"


def label(cfg) -> str:
    """The guide program's name for messages ("PHD2", "MetaGuide")."""
    return LABELS[guider_app(cfg)]


def commission_key(cfg) -> str | None:
    """The commissioning record's key for a guider that PhotonScript cannot
    see a camera through (no PHD2 audit): the program itself. None for PHD2
    (the record stays per guide camera, PS-190)."""
    app = guider_app(cfg)
    return None if app == "phd2" else app


# ninaAPI guider State -> the GuidingState values the agent records per sub.
_STATES = {
    "guiding": "guiding",
    "settling": "settling",
    "calibrating": "calibrating",
    "lostlock": "lost_star",
    "loststar": "lost_star",
    "starlost": "lost_star",
    "looping": "stopped",
    "stopped": "stopped",
    "idle": "stopped",
    "paused": "stopped",
    "error": "error",
}


def nina_state(v) -> str:
    """NINA's guider state ('Guiding', 'LostLock', 'Looping', ...) as a
    GuidingState value; unknown or empty reads 'stopped'."""
    s = "".join(ch for ch in str(v or "").lower() if ch.isalnum())
    return _STATES.get(s, "stopped")


def _arcsec(node) -> float | None:
    """ninaAPI RMS node: {"Pixel": p, "Arcseconds": a} (or a bare number)."""
    if isinstance(node, dict):
        node = node.get("Arcseconds", node.get("arcseconds"))
    try:
        x = float(node)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def nina_view(payload) -> dict:
    """NINA #1's /equipment/guider/info -> {readable, connected, name,
    state, rms_ra_arcsec, rms_dec_arcsec, rms_total_arcsec}. RMS values are
    None when NINA has none (MetaGuide may not report them). Never raises."""
    out = {"readable": False, "connected": None, "name": None, "state": "stopped",
           "rms_ra_arcsec": None, "rms_dec_arcsec": None, "rms_total_arcsec": None}
    if not isinstance(payload, dict):
        return out
    p = payload.get("Response", payload)
    if not isinstance(p, dict):
        return out
    conn = p.get("Connected")
    name = p.get("Name") or p.get("DisplayName") or None
    rms = p.get("RMSError") if isinstance(p.get("RMSError"), dict) else {}
    ra, dec, tot = _arcsec(rms.get("RA")), _arcsec(rms.get("Dec")), _arcsec(rms.get("Total"))
    if tot is None and ra is not None and dec is not None:
        tot = math.hypot(ra, dec)
    out.update(readable=True, connected=bool(conn) if conn is not None else None,
               name=str(name) if name else None, state=nina_state(p.get("State")),
               rms_ra_arcsec=ra, rms_dec_arcsec=dec, rms_total_arcsec=tot)
    if out["connected"] is False:
        out["state"] = "stopped"
    return out


def name_matches(cfg, name) -> bool | None:
    """Does NINA's connected guider name look like guider_app? None when
    there is nothing to compare (no name, or guider_app none)."""
    app = guider_app(cfg)
    if not name or app == "none":
        return None
    s = "".join(ch for ch in str(name).lower() if ch.isalnum())
    return app in s


def window_rms(samples, t0: float, t1: float) -> dict:
    """The sub's guide RMS from NINA guider samples [(t, state, rms_total)]
    taken inside [t0, t1]: the median RMS of the guiding samples. frames =
    samples seen, drops = samples with the star lost. rms_arcsec None
    without a guiding sample that has an RMS."""
    inside = [s for s in (samples or []) if t0 <= s[0] <= t1]
    vals = sorted(s[2] for s in inside
                  if s[1] in ("guiding", "settling") and s[2] is not None)
    drops = sum(1 for s in inside if s[1] == "lost_star")
    if not vals:
        return {"rms_arcsec": None, "frames": len(inside), "drops": drops}
    n = len(vals)
    med = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0
    return {"rms_arcsec": round(med, 3), "frames": len(inside), "drops": drops}
