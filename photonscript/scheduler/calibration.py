"""Calibration frames: inventory health + dark/bias capture sequences.

Setup reality at AARO Pier 3: no shutter and no flat panel. Darks and bias
need external darkness — the closed roll-off roof at night (unsafe/cloudy
nights are perfect). Flats are dusk/dawn sky flats (generation pending a
NINA template export to confirm the auto-exposure-flat instruction type).

Staleness guidance: flats age with dust/optics changes (45 d), darks with
sensor drift (90 d), bias rarely (180 d).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path

from photonscript.scheduler.runs import _CAL_DIRS, _is_calibration

logger = logging.getLogger(__name__)

# Piggyback OSC loop container names (PS-78): structural loops, not targets.
# shared/target_names imports them so a sub named after one of these reads as
# unattributed and the PS-51 time correlation names it instead.
OSC_LIGHT_LOOP_NAME = "OSC_LIGHT_LOOP"
OSC_IMAGE_PASS_NAME = "OSC_IMAGE_PASS"
OSC_LIGHTS_UNTIL_DAWN_NAME = "OSC_LIGHTS_UNTIL_DAWN"
PIGGYBACK_LOOP_CONTAINER_NAMES = (OSC_LIGHT_LOOP_NAME, OSC_IMAGE_PASS_NAME,
                                  OSC_LIGHTS_UNTIL_DAWN_NAME)
# PS-25 resume debounce pieces (no exposures inside, so not structural loops).
OSC_RESUME_HOLD_NAME = "OSC_RESUME_HOLD"
# 2026-10-14: owed OSC darks while the roof is closed mid-night (no exposure
# of a light inside, so not a structural light loop)
OSC_CLOSED_ROOF_DARKS_NAME = "OSC_CLOSED_ROOF_DARKS"
OSC_WAIT_SAFE_CONFIRM_NAME = "WAIT_SAFE_CONFIRM_OR_ASTRO_DAWN"
# 2026-10-16 (a closed-roof night with zero darks): the waits before the
# first lights take the owed darks while the roof is closed. The night-start
# OSC_DARKS_IF_UNSAFE runs inside WAIT_SAFE_WITH_OSC_DARKS (a retry loop: a
# cooler-gate skip ends one try, the next pass gates again), and
# WAIT_SAFE_FOR_FIRST_OSC_LIGHTS (after astro dusk) carries
# OSC_DARKS_BEFORE_FIRST_LIGHTS the same way. Each darks container ends with
# DARKS_DONE_WAIT_SAFE, so a finished set holds there until safe instead of
# letting the retry loop shoot the set again.
OSC_DARKS_WAIT_NAME = "WAIT_SAFE_WITH_OSC_DARKS"
OSC_WAIT_FIRST_LIGHTS_NAME = "WAIT_SAFE_FOR_FIRST_OSC_LIGHTS"
OSC_FIRST_LIGHTS_DARKS_NAME = "OSC_DARKS_BEFORE_FIRST_LIGHTS"
DARKS_DONE_HOLD_NAME = "DARKS_DONE_WAIT_SAFE"
OSC_ROOF_OPEN_NOTICE_NAME = "OSC_ROOF_OPEN_NOTICE"
# PS-175: OSC lights only in astronomical dark. The first light waits for
# astro dusk (the RC16's own night loop starts there, or at nautical dusk +10
# on a narrowband-first night, so astro dusk is also on or after its first
# target), and the light loop ends at astro dawn. Twilight subs were trash
# (2026-10-07: 4 x 300 s at the RC16 startup position 18:54-19:14 MST, all
# rejected by hand). The OSC dawn flats keep their nautical-dawn timing
# (PS-163).
OSC_LIGHTS_DUSK = ("DuskProvider", 0)
OSC_LIGHTS_DAWN = ("DawnProvider", 0)
OSC_WAIT_DUSK_NAME = "WAIT_ASTRO_DUSK_FOR_OSC_LIGHTS"
# PS-149: the unconditional wait that ends every OSC_LIGHTS_UNTIL_DAWN pass
OSC_PASS_PACE_S = 30

STALE_DAYS = {"FLAT": 45, "DARK": 90, "BIAS": 180}
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}$")
_CAL_TYPES = ("BIAS", "DARK", "FLAT")


def _norm_cal_type(name: str) -> str:
    """DARKS -> DARK, FLATS -> FLAT, BIAS -> BIAS (not 'BIA')."""
    up = str(name).upper()
    return {"BIAS": "BIAS", "BIASES": "BIAS"}.get(up, up.rstrip("S"))


def _iter_watch_frames(root: Path):
    """NINA output layout: <watch>/<YYYY-MM-DD>/.../<TYPE>/*.fits"""
    if not root.exists():
        return
    for d in sorted(p for p in root.iterdir()
                    if p.is_dir() and _DATE_RE.match(p.name)):
        for f in d.rglob("*.fits"):
            parts = f.relative_to(d).parts
            if not _is_calibration(parts):
                continue
            typ = next((_norm_cal_type(p) for p in parts
                        if p.upper() in _CAL_DIRS), "CAL")
            if typ == "SNAPSHOT":
                continue
            yield typ, d.name, f


def _iter_library_frames(lib: Path):
    """Librarian layout: <lib>/Calibration/<TYPE>/<YYYY-MM-DD>/*.fits

    build_library() hardlinks frames here; once the NINA output dir is
    pruned/archived this tree is the only surviving copy, so calibration
    discovery has to look here too or the library reads as empty.
    """
    cal = lib / "Calibration"
    if not cal.exists():
        return
    for tdir in sorted(p for p in cal.iterdir() if p.is_dir()):
        typ = _norm_cal_type(tdir.name)
        if typ not in _CAL_TYPES:
            continue
        for ddir in sorted(p for p in tdir.iterdir()
                           if p.is_dir() and _DATE_RE.match(p.name)):
            for f in ddir.rglob("*.fits"):
                yield typ, ddir.name, f


def iter_calibration_frames(config):
    """Yield (type, night_date, path) across every place frames may live.

    Scans the NINA output dir first, then the librarian tree. Library
    entries are hardlinks of watch-dir files, so dedupe on
    (type, date, filename) to avoid double-counting.
    """
    from photonscript.scheduler.runs import library_root

    seen: set[tuple[str, str, str]] = set()
    sources = [_iter_watch_frames(Path(config.image_watch_dir))]
    try:
        sources.append(_iter_library_frames(library_root(config)))
    except Exception:  # noqa: BLE001 - library dir misconfigured; watch dir still counts
        logger.warning("library_root unavailable for calibration scan", exc_info=True)
    for src in sources:
        for typ, date, f in src:
            key = (typ, date, f.name)
            if key in seen:
                continue
            seen.add(key)
            yield typ, date, f


def calibration_health(config) -> dict:
    """Latest capture per type across every night folder + staleness."""
    from astropy.io import fits as _fits

    latest: dict[str, str] = {}     # type -> newest date
    totals: dict[str, int] = {}
    files_by_type_date: dict[tuple, list[Path]] = {}
    for typ, date, f in iter_calibration_frames(config):
        totals[typ] = totals.get(typ, 0) + 1
        if date >= latest.get(typ, ""):
            latest[typ] = date
        files_by_type_date.setdefault((typ, date), []).append(f)

    today = datetime.now().date()
    out = {}
    for typ in ("BIAS", "DARK", "FLAT"):
        if typ not in latest:
            out[typ] = {"latest": None, "age_days": None, "total": 0,
                        "stale": True, "detail": {}, "location": None,
                        "note": "none on disk"}
            continue
        newest = latest[typ]
        age = (today - datetime.strptime(newest, "%Y-%m-%d").date()).days
        # Detail (filters / exposures) from the newest session's headers
        detail: dict[str, int] = {}
        for f in files_by_type_date.get((typ, newest), [])[:400]:
            try:
                hdr = _fits.getheader(f)
            except Exception:  # noqa: BLE001
                continue
            key = (str(hdr.get("FILTER", "?")) if typ == "FLAT"
                   else f"{float(hdr.get('EXPTIME', 0)):g}s")
            detail[key] = detail.get(key, 0) + 1
        loc = sorted({str(f.parent) for f in
                      files_by_type_date.get((typ, newest), [])})
        out[typ] = {"latest": newest, "age_days": age,
                    "location": loc[0] if loc else None,
                    "count_latest": len(files_by_type_date.get((typ, newest), [])),
                    "total": totals.get(typ, 0),
                    "stale": age > STALE_DAYS[typ],
                    "stale_after_days": STALE_DAYS[typ],
                    "detail": detail}

    # Per-bucket latest ACROSS sessions: a filter's newest flat set (or an
    # exposure's newest dark set) is often older than the newest session of
    # that type - e.g. tonight's S/H/O flats hide July's RGB set. Walk
    # sessions newest-first until every bucket is seen (8-session cap).
    try:
        rev = config.reverse_filter_map()
    except Exception:  # noqa: BLE001
        rev = {}
    for typ in ("FLAT", "DARK"):
        if typ not in latest:
            continue
        buckets: dict[str, dict] = {}
        dates = sorted({d for (t, d) in files_by_type_date if t == typ},
                       reverse=True)[:8]
        for dt in dates:
            counts: dict[str, int] = {}
            for f in files_by_type_date.get((typ, dt), [])[:400]:
                try:
                    hdr = _fits.getheader(f)
                except Exception:  # noqa: BLE001
                    continue
                if typ == "FLAT":
                    raw = str(hdr.get("FILTER", "?"))
                    key = rev.get(raw, raw)
                else:
                    key = f"{float(hdr.get('EXPTIME', 0)):g}s"
                counts[key] = counts.get(key, 0) + 1
            age_d = (today - datetime.strptime(dt, "%Y-%m-%d").date()).days
            for k, v in counts.items():
                if k not in buckets:
                    buckets[k] = {"date": dt, "count": v, "age_days": age_d}
        out[typ]["by_bucket"] = buckets

    # --- Per-camera view (INSTRUME) ------------------------------------------
    # The flat aggregate above hides that one camera may have NO calibration at
    # all: at AARO the mono AP26MC has darks/bias/flats while the OSC AP26CC has
    # none, so OSC lights were integrating uncalibrated. Split by camera so that
    # gap is visible. One header read per (type,date) bucket keeps it cheap.
    def _bucket_camera(files) -> str:
        for f in files[:5]:
            try:
                return str(_fits.getheader(f).get("INSTRUME", "?")).strip() or "?"
            except Exception:  # noqa: BLE001
                continue
        return "?"

    by_camera: dict[str, dict] = {}
    for (typ, date), files in files_by_type_date.items():
        cam = _bucket_camera(files)
        slot = by_camera.setdefault(cam, {})
        t = slot.setdefault(typ, {"total": 0, "latest": None,
                                  "count_latest": 0, "buckets": {}})
        t["total"] += len(files)
        age_d = (today - datetime.strptime(date, "%Y-%m-%d").date()).days
        t["buckets"][date] = {"count": len(files), "age_days": age_d}
        if t["latest"] is None or date > t["latest"]:
            t["latest"] = date
            t["count_latest"] = len(files)
    for _cam, _types in by_camera.items():
        for _typ, _t in _types.items():
            if _t["latest"]:
                _t["age_days"] = (today - datetime.strptime(
                    _t["latest"], "%Y-%m-%d").date()).days
                _t["stale"] = _t["age_days"] > STALE_DAYS[_typ]
    out["by_camera"] = by_camera
    out["cameras"] = sorted(c for c in by_camera if c != "?")

    # Flag a dual-rig setup where a camera has no calibration at all.
    if getattr(config, "piggyback_enabled", False):
        have_types = {c: set(by_camera[c]) for c in by_camera if c != "?"}
        missing = [c for c, ts in have_types.items()
                   if ts != set(_CAL_TYPES)]
        if len(by_camera) < 2 or missing:
            out["multi_camera_note"] = (
                "Piggyback (OSC) enabled — calibration present for "
                f"{sorted(have_types) or 'no cameras'}. A camera missing here "
                "integrates UNCALIBRATED; capture its BIAS/DARK/FLAT.")
    return out


def generate_darks_json(config, darks: list[tuple[float, int]],
                        bias_count: int = 50, *, safety_gated: bool = False,
                        warm_minutes: float = 3.0,
                        cover_closed: bool = False) -> tuple[str, float]:
    """NINA sequence: cool -> BIAS -> DARK exposures -> warm (bias first: a
    bias set that lands before the darks lets the dark QA judge them against
    tonight's bias level, not a drifted older one).

    Mount untouched; run only with the roof closed at night (no shutter).
    Returns (json_text, estimated_minutes).

    PS-113 (calibration_capture): safety_gated adds LoopWhileUnsafe to every
    exposure block, so NINA itself stops shooting darks the moment its
    safety monitor reads safe (roof open); bias_count 0 leaves the bias
    block out; warm_minutes is the End-area warm.

    PS-189 cover_closed (a Piggy-600 job on its Wanderer Cover): the Start
    area connects the Flat Panel, turns the panel off and closes the cover
    before cooling; the End area leaves it closed (closed by day).
    """
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _make_typed, _pushover, _connect,
        _cool_camera_bounded, _warm_camera)

    def _exposures(name, exp_s, count, image_type):
        conds = ([_make_typed("NINA.Sequencer.Conditions.LoopWhileUnsafe, "
                              "NINA.Sequencer")] if safety_gated else [])
        return _seq_container(name, [
            _make_typed(
                "NINA.Sequencer.SequenceItem.Imaging.TakeExposure, "
                "NINA.Sequencer",
                ExposureTime=exp_s,
                Gain=config.default_gain, Offset=config.default_offset,
                Binning=_make_typed(
                    "NINA.Core.Model.Equipment.BinningMode, NINA.Core",
                    X=1, Y=1),
                ImageType=image_type, ExposureCount=0,
                ErrorBehavior=0, Attempts=1),
        ], conditions=conds + [_make_typed(
            "NINA.Sequencer.Conditions.LoopCondition, NINA.Sequencer",
            CompletedIterations=0, Iterations=count)])

    from photonscript.scheduler import flat_cover
    _cover_start = flat_cover.start_items() if cover_closed else []
    _cover_end = flat_cover.end_items() if cover_closed else []
    total_min = (sum(e * c for e, c in darks) + 0.005 * bias_count) / 60 + 12
    dark_items = [_exposures(f"DARK {e:g}s x{c}", e, c, "DARK")
                  for e, c in darks]
    plan_txt = ", ".join(f"{e:g}s×{c}" for e, c in darks)
    bias_items = ([_exposures(f"BIAS x{bias_count}", 0.001, bias_count, "BIAS")]
                  if bias_count > 0 else [])

    root = _seq_container(
        "PhotonScript_Calibration",
        [
            _seq_container("Start", [_seq_container("Calibration startup", [
                _pushover("Calibration",
                          (f"bias only starting: {bias_count} bias, any roof "
                           f"state: ~{total_min:.0f} min") if not darks else
                          (f"darks starting: {bias_count} bias first, then "
                           f"{plan_txt}: "
                           + ("cover closed. " if cover_closed
                              else "roof must be CLOSED. ")
                           + f"~{total_min:.0f} min")),
                _connect("Camera"),
                *_cover_start,
                _cool_camera_bounded(config.camera_setpoint_c, 2.0, config),
            ])], container_type="NINA.Sequencer.Container.StartAreaContainer,"
                " NINA.Sequencer"),
            _seq_container("Targets",
                           bias_items + dark_items,
                           container_type="NINA.Sequencer.Container."
                           "TargetAreaContainer, NINA.Sequencer"),
            _seq_container("End", [_seq_container("Calibration shutdown", [
                _pushover("Calibration", "darks + bias complete — warming"),
                *_cover_end,
                _warm_camera(warm_minutes),
            ])], container_type="NINA.Sequencer.Container.EndAreaContainer, "
                "NINA.Sequencer"),
        ],
        container_type="NINA.Sequencer.Container.SequenceRootContainer, "
                       "NINA.Sequencer",
    )
    from photonscript.scheduler.nina_sequence_json import link_parents
    return json.dumps(link_parents(root), indent=2), total_min


def _pb_gain_offset(config) -> tuple[int, int]:
    """OSC (piggyback) capture gain/offset. The OSC images at its own values
    (100/256), NOT the mono RC16's default_gain/offset (200/…) — so its darks,
    bias and flats MUST be shot at these or they won't calibrate the lights."""
    return (int(getattr(config, "piggyback_default_gain", 100)),
            int(getattr(config, "piggyback_default_offset", 256)))


def count_matching_darks(config, exp_s: float, *, gain: int | None = None,
                         offset: int | None = None,
                         setpoint: float | None = None,
                         readout: str | None = None) -> int:
    """Darks on disk (within the library age window) matching the epoch:
    exposure + gain + offset + setpoint temperature + (PS-128) readout mode.
    gain/offset/setpoint/readout default to the config's (the mono RC16's;
    a rig_config view carries the piggyback's) so the two cameras' dark
    libraries don't cross-count (gain 200 vs 100). A dark with no readout
    keyword is assumed to be at the config's camera_readout_mode; a blank
    camera_readout_mode matches any readout."""
    from astropy.io import fits as _fits
    from photonscript.shared.rigs import header_readout, normalize_readout
    gain = config.default_gain if gain is None else gain
    offset = config.default_offset if offset is None else offset
    setpoint = config.camera_setpoint_c if setpoint is None else setpoint
    ro_default = normalize_readout(getattr(config, "camera_readout_mode", "HCG"))
    readout = ro_default if readout is None else normalize_readout(readout)
    since = _view_readout_since(config)   # PS-182
    cal_days = int(getattr(config, "library_cal_days", 120))
    cutoff = (datetime.now() - __import__("datetime")
              .timedelta(days=cal_days)).strftime("%Y-%m-%d")
    bad = _qa_failed_keys(config)
    n = 0
    for typ, date, f in iter_calibration_frames(config):
        if typ != "DARK" or date < cutoff:
            continue
        if f"{typ}/{date}/{f.name}" in bad:
            continue  # PS-113: QA failed (its watch-dir original still exists)
        try:
            h = _fits.getheader(f)
        except Exception:  # noqa: BLE001
            continue
        if (abs(float(h.get("EXPTIME", -1)) - exp_s) < 0.5
                and int(h.get("GAIN", -1)) == gain
                and int(h.get("OFFSET", -1)) == offset
                and abs(float(h.get("SET-TEMP", 99)) - setpoint) < 1.5
                and (not readout
                     or _hdr_readout(h, date, ro_default, since) == readout)):
            n += 1
    return n


def _view_readout_since(config) -> str | None:
    """PS-182: rig_readout_since for a scan view (the piggyback view carries
    its own date in camera_readout_since)."""
    from photonscript.shared.rigs import rig_readout_since
    return rig_readout_since(config, "rc16")


def _hdr_readout(h, date: str, default: str | None, since: str | None) -> str | None:
    """PS-182: a header's readout mode; none recorded = `default`, unless
    the frame is older than `since` (then unknown, None)."""
    from photonscript.shared.rigs import header_readout
    ro = header_readout(h)[0]
    if ro:
        return ro
    if since and date < since:
        return None
    return default


def dark_epoch(config, rig: str = "rc16") -> dict:
    """PS-122: gain / offset / setpoint a rig's night dark quota fills at.
    Reads the rig's own keys, so the base config and the rig view agree
    (never re-wraps a view: rig_config on a view nests its library dir).
    PS-128: plus the readout mode (rig_readout; None = not matched)."""
    from photonscript.shared.rigs import rig_readout
    if rig == "rc16":
        return {"gain": int(config.default_gain),
                "offset": int(config.default_offset),
                "setpoint": float(config.camera_setpoint_c),
                "readout": rig_readout(config, rig)}
    gain, offset = _pb_gain_offset(config)
    return {"gain": gain, "offset": offset,
            "setpoint": float(getattr(config, "piggyback_setpoint_c", 0.0)),
            "readout": rig_readout(config, rig)}


def quota_exposures(config, rig: str = "rc16") -> list[float]:
    """PS-122: the dark lengths the night quota fills for a rig. RC16: config
    dark_exposures plus the PS-66 unguided cap (dark_library_exposures);
    Piggy-600: piggyback_dark_exposures. One list for the armer, the
    companion and the Calibration owed view."""
    if rig == "rc16":
        from photonscript.scheduler.nina_sequence_json import dark_library_exposures
        return dark_library_exposures(config)
    out: list[float] = []
    for tok in str(getattr(config, "piggyback_dark_exposures", "120")).split(","):
        try:
            out.append(float(tok.strip()))
        except ValueError:
            continue
    return out


def night_dark_exposures(config, rig: str = "rc16") -> list[float]:
    """PS-160: the dark lengths a night fills: quota_exposures plus the
    on-epoch lengths the rig's lights actually used that the config list
    lacks (calibration_owed.light_dark_lengths, capped; the Piggy-600's
    300 s lights against 120 s darks). The RC16 unsafe darks and the
    Piggy-600 companion size their blocks with this; the Calibration owed
    view marks the same lengths as filled automatically."""
    base = quota_exposures(config, rig)
    try:
        from photonscript.scheduler.calibration_owed import light_dark_lengths
        extra = light_dark_lengths(config, rig, quota=base)
    except Exception:  # noqa: BLE001 - never break the quota over coverage
        logger.warning("lights-driven dark lengths failed", exc_info=True)
        extra = []
    out = base + [e for e in extra if not any(abs(e - b) < 0.5 for b in base)]
    # learned unguided limits: the lengths the planner will use (and the
    # probe step) get darks before the lights need them
    try:
        from photonscript.scheduler.unguided_limits import learned_dark_lengths
        learned = learned_dark_lengths(config, rig)
    except Exception:  # noqa: BLE001
        logger.warning("learned unguided dark lengths failed", exc_info=True)
        learned = []
    out = out + [e for e in learned if not any(abs(e - b) < 0.5 for b in out)]
    # Piggy HDR (2026-10-28): the active goals' HDR short lengths (15 s on
    # M42) get darks before their lights need them
    try:
        from photonscript.scheduler.calibration_owed import goal_hdr_dark_lengths
        goal = [g["exp_s"] for g in goal_hdr_dark_lengths(config, rig)]
    except Exception:  # noqa: BLE001
        logger.warning("goal HDR dark lengths failed", exc_info=True)
        goal = []
    return out + [e for e in goal if not any(abs(e - b) < 0.5 for b in out)]


def darks_have(config, rig: str, exp_s: float, *, gain: int | None = None,
               offset: int | None = None, setpoint: float | None = None,
               readout: str | None = None,
               store: dict | None = None) -> int:
    """PS-122: darks that count toward the quota for one exposure, the one
    rule the night quota (RC16 armer, Piggy-600 companion), readiness and the
    Calibration owed view share. Once the rig has a calibration QA store
    (calibration_qa_mode not off) only QA-passed frames count; without one,
    the header count minus QA-failed frames (count_matching_darks).
    `config` is the rig's scan view (the base config for the RC16); the
    epoch defaults to dark_epoch(rig). PS-128: only darks at the readout
    mode count (the rig's lights' mode by default; a dark whose header has
    no readout keyword is assumed to be at the rig's)."""
    from photonscript.shared.rigs import normalize_readout
    ep = dark_epoch(config, rig)
    if gain is not None:
        ep["gain"] = int(gain)
    if offset is not None:
        ep["offset"] = int(offset)
    if setpoint is not None:
        ep["setpoint"] = float(setpoint)
    if readout is not None:
        ep["readout"] = normalize_readout(readout)
    if ep["readout"] is None:
        ep["readout"] = ""   # readout not matched ("" = match any, both counters)
    try:
        from photonscript.scheduler import calibration_qa as cq
        if cq.mode(config) != "off":
            st = store if store is not None else cq.load_store(config, rig)
            if st["frames"]:
                return cq.count_passed_darks(config, rig, exp_s, store=st, **ep)
    except Exception:  # noqa: BLE001 - never break the quota over QA
        logger.warning("QA dark count failed; using the header count", exc_info=True)
    return count_matching_darks(config, exp_s, **ep)


def dark_quota(config, rig: str, exp_s: float, *, store: dict | None = None,
               **epoch) -> dict:
    """PS-122: {"exp_s", "have", "quota", "need"} for one dark length:
    quota = dark_target_count, need = quota - have (never below 0)."""
    quota = int(getattr(config, "dark_target_count", 30))
    have = darks_have(config, rig, exp_s, store=store, **epoch)
    return {"exp_s": float(exp_s), "have": have, "quota": quota,
            "need": max(0, quota - have)}


def _qa_failed_keys(config) -> set:
    """PS-113: "<TYPE>/<date>/<name>" of every calibration frame QA failed
    (either rig's store), so the dark quota refills instead of counting a
    quarantined frame whose NINA original is still in the watch dir. Frames
    never QA'd still count. Empty with calibration_qa_mode=off."""
    try:
        from photonscript.scheduler import calibration_qa as cq
        if cq.mode(config) == "off":
            return set()
        out = set()
        for rig in ("rc16", "piggyback"):
            for k, r in cq.load_store(config, rig)["frames"].items():
                if r.get("verdict") == "fail":
                    out.add(k)
        return out
    except Exception:  # noqa: BLE001 - never break the quota over QA
        return set()


def days_since_last_bias(config, rig: str = "rc16") -> int | None:
    """Age (in days) of the newest USABLE bias session, or None when the
    rig has none. PS-182: once the rig has a calibration QA store (QA mode
    not off) that is the newest QA-passed session at the rig's epoch
    (gain, offset, SET-TEMP, readout: calibration_qa.passed_bias_sessions,
    the very count the owed view and the completeness model use). Without
    a store: the header scan, one header per session for the readout mode
    and SET-TEMP (PS-128: a session shot at another readout than the
    rig's lights, the RC16's LCG bias of July vs its HCG lights, does not
    count; a frame with no readout keyword, or an unreadable one, counts as
    the rig's unless older than rig_readout_since)."""
    newest = newest_usable_bias(config, rig)
    if newest is None:
        return None
    return (datetime.now().date()
            - datetime.strptime(newest, "%Y-%m-%d").date()).days


def newest_usable_bias(config, rig: str = "rc16") -> str | None:
    """PS-182: date of the newest usable bias session (see
    days_since_last_bias), None when there is none."""
    from photonscript.shared.rigs import rig_readout, rig_readout_since
    ep = dark_epoch(config, rig)
    try:
        from photonscript.scheduler import calibration_qa as cq
        if cq.mode(config) != "off":
            store = cq.load_store(config, rig)
            if store["frames"]:
                by = cq.passed_bias_sessions(config, rig, gain=ep["gain"],
                                             offset=ep["offset"],
                                             readout=ep["readout"] or "",
                                             setpoint=ep["setpoint"], store=store)
                return max(by) if by else None
    except Exception:  # noqa: BLE001 - fall back to the header scan
        logger.warning("QA bias sessions failed; using the header scan", exc_info=True)
    want = rig_readout(config, rig)
    since = rig_readout_since(config, rig)
    sessions: dict[str, Path] = {}
    for typ, date, f in iter_calibration_frames(config):
        if typ == "BIAS":
            sessions.setdefault(date, f)
    for date in sorted(sessions, reverse=True):
        ro, st = _session_readout(sessions[date], want, date=date, since=since)
        if want and ro != want:
            continue
        if st is not None and abs(st - ep["setpoint"]) >= 1.5:
            continue
        return date
    return None


def _session_readout(f: Path, default: str | None, *, date: str = "",
                     since: str | None = None) -> tuple[str | None, float | None]:
    """PS-128: (readout mode, SET-TEMP) of one frame (its session's); the
    default readout when the header has none (PS-182: unknown when older
    than `since`) or cannot be read; SET-TEMP None when not readable."""
    try:
        from astropy.io import fits as _fits
        h = _fits.getheader(f)
    except Exception:  # noqa: BLE001
        return default, None
    st = h.get("SET-TEMP")
    try:
        st = float(st) if st is not None else None
    except (TypeError, ValueError):
        st = None
    return _hdr_readout(h, date, default, since), st


def stale_flat_filters(config) -> list[str]:
    """Canonical filter names whose newest flat set is missing or stale.

    PS-160: also stale when older than the rig's optics change
    (calibration_flats_reset); PS-164: or when the lights' focuser position
    / rotator moved past calibration_flats_focus_steps /
    calibration_flats_rotator_deg from the newest QA-passed set; PS-294: or
    when that set is short of flat_count (calibration_flats_short_owed),
    the same rule the owed report uses; with calibration_flats_as_used only the
    filters the RC16's lights used in the owed lookback (every stale filter
    while no lights are logged); missing sets first, then oldest first."""
    from photonscript.scheduler.calibration_owed import (flats_reset_date,
                                                         used_filters)
    health = calibration_health(config)
    bb = (health.get("FLAT") or {}).get("by_bucket") or {}
    reset = flats_reset_date(config, "rc16")
    used = None
    if getattr(config, "calibration_flats_as_used", True):
        try:
            used = used_filters(config, "rc16") or None
        except Exception:  # noqa: BLE001 - fall back to every filter
            logger.warning("flats as used: lights unavailable", exc_info=True)
    order = ("Ha", "OIII", "SII", "R", "G", "B", "L")
    try:   # PS-164: focus / rotator moved since the newest flat set
        from photonscript.scheduler.calibration_owed import optics_moved_filters
        moved = optics_moved_filters(config, "rc16")
    except Exception:  # noqa: BLE001 - never block the dawn flats on this
        logger.warning("flats vs focus check unavailable", exc_info=True)
        moved = set()
    short: set = set()
    if getattr(config, "calibration_flats_short_owed", True):
        try:   # PS-294: a short newest set is owed too, as in the report
            from photonscript.scheduler.calibration_owed import short_flat_filters
            short = short_flat_filters(config, "rc16")
        except Exception:  # noqa: BLE001 - never block the flats on this
            logger.warning("short flat set check unavailable", exc_info=True)
    out = []
    for f in order:
        if used is not None and f not in used:
            continue
        b = bb.get(f)
        if (b is None or b.get("age_days", 9999) > STALE_DAYS["FLAT"]
                or (reset and str(b.get("date") or "") < reset)
                or f in moved or f in short):
            out.append(f)
    out.sort(key=lambda f: (bb.get(f) is not None,
                            -int((bb.get(f) or {}).get("age_days", 0) or 0),
                            order.index(f)))
    return out


def _osc_sky_flat(count: int, gain: int, offset: int, attempts: int = 1,
                  min_exp: float = 0.1, max_exp: float = 30.0) -> dict:
    """A SkyFlat block for a one-shot-color rig (no filter wheel): NINA's
    auto-exposure flat loop, mirroring _sky_flat with a filterless
    SwitchFilter. PS-132: NINA's SkyFlat looks its SwitchFilter child up with
    First(), so leaving it out made Validate throw on NINA #2 every few
    seconds and Start did nothing (2026-10-05); Filter null validates clean
    without a wheel (nina_sequence_json._switch_filter_none)."""
    from photonscript.scheduler.nina_sequence_json import (
        SKY_FLAT_TOLERANCE, _seq_container, _make_typed, _switch_filter_none)
    loop = _seq_container(
        f"{count} flats",
        [_make_typed(
            "NINA.Sequencer.SequenceItem.Imaging.TakeExposure, NINA.Sequencer",
            ExposureTime=0.0, Gain=gain, Offset=offset,
            Binning=_make_typed(
                "NINA.Core.Model.Equipment.BinningMode, NINA.Core", X=1, Y=1),
            ImageType="FLAT", ExposureCount=0, ErrorBehavior=0, Attempts=1)],
        conditions=[_make_typed(
            "NINA.Sequencer.Conditions.LoopCondition, NINA.Sequencer",
            CompletedIterations=0, Iterations=count)])
    sf = _seq_container(
        "Sky flats OSC", [_switch_filter_none(), loop],
        container_type="NINA.Sequencer.SequenceItem.FlatDevice.SkyFlat, "
                       "NINA.Sequencer")
    sf["IsExpanded"] = False
    sf["Attempts"] = max(1, int(attempts))   # dawn: dawn_flat_attempts
    sf.update(MinExposure=float(min_exp), MaxExposure=float(max_exp),
              HistogramTargetPercentage=0.5,
              HistogramTolerancePercentage=SKY_FLAT_TOLERANCE, ShouldDither=False,
              DitherPixels=3.0, DitherSettleTime=5.0)
    return sf


FLATS_WHEN = ("dawn", "dusk", "both")


def flats_when(config) -> str:
    """2026-10-21: when sky flats are shot: dawn | dusk | both (default;
    an unknown value reads as both)."""
    v = str(getattr(config, "flats_when", "both") or "both").strip().lower()
    return v if v in FLATS_WHEN else "both"


NARROWBAND_FILTERS = ("Ha", "OIII", "SII")
RC16_FLAT_ORDER = ("Ha", "OIII", "SII", "R", "G", "B", "L")


def dusk_flat_filters(config, filters) -> list[str]:
    """The RC16 filters of `filters` the dusk run may plan: narrowband only
    with dusk_flats_narrowband (default on since flats v2, 2026-10-24: the
    sky model plans narrowband only while its window, before sunset, is
    still ahead; on 10-23 at sunset + 15 the RC16's Ha and OIII were about
    30x short of the target at the 30 s cap). The rest stay owed for the
    dawn set."""
    keep_nb = bool(getattr(config, "dusk_flats_narrowband", True))
    return [f for f in filters if keep_nb or f not in NARROWBAND_FILTERS]


def flats_shot_today(config) -> set[str]:
    """RC16 filters whose newest flat set was shot today (local date, age 0
    days): with flats_when=both the dawn flats leave these out, so a set the
    dusk flats refreshed this evening is not shot again at dawn."""
    try:
        bb = (calibration_health(config).get("FLAT") or {}).get("by_bucket") or {}
    except Exception:  # noqa: BLE001 - never break the dawn flats on this
        logger.warning("flats shot today: health unavailable", exc_info=True)
        return set()
    return {f for f, b in bb.items()
            if (b or {}).get("age_days") is not None and int(b["age_days"]) <= 0}


def piggyback_flat_status(config) -> dict:
    """2026-10-21: the Piggy-600's OSC flat set from the Calibration owed
    view: {"owed": bool, "reasons": [...], "shot_today": bool}. Owed = no
    set, stale, short of piggyback_flat_count, older than an optics change
    or the focus / rotator moved. Not owed (and not shot today) when the
    piggyback is off or the view fails."""
    out = {"owed": False, "reasons": [], "shot_today": False}
    if not getattr(config, "piggyback_enabled", False):
        return out
    try:
        from photonscript.scheduler.calibration_owed import owed_report
        rep = owed_report(config, "piggyback")
        flats = [f for r in rep.get("rigs", []) if r.get("rig") == "piggyback"
                 for f in r.get("flats", [])]
    except Exception:  # noqa: BLE001
        logger.warning("piggyback flat status unavailable", exc_info=True)
        return out
    for f in flats:
        if f.get("owed"):
            out["owed"] = True
            out["reasons"] += [f"{f.get('filter')}: {x}" for x in f.get("reasons") or []]
        if f.get("age_days") is not None and int(f["age_days"]) <= 0:
            out["shot_today"] = True
    return out


def dusk_flat_times(config, now: datetime | None = None) -> dict | None:
    """2026-10-21: this evening's dusk-flat timeline (naive UTC datetimes),
    anchored on the LOCAL evening date (the old UTC-date anchor lost the
    window at 00:00Z, about 40 min before sunset at AARO):
      sunset, naut_dusk, preconfig (astro dusk - arm_preconfig_lead_min),
      open   = sunset - dusk_flats_lead_min (dispatch window opens)
      start  = sunset + 15 (RC16 flats begin)
      osc_start = sunset + piggyback_dusk_flat_offset_min
      stop   = min(nautical dusk, pre-config) - dusk_flats_end_margin_min
               (no flat set runs past it; then the RC16 parks)
      last_dispatch = stop - 15 (later than this: too late tonight)
    None when the sun times cannot be computed."""
    from datetime import timedelta
    from photonscript.scheduler import night_plan as _np
    from photonscript.shared.localtime import night_base_date
    now = now or datetime.utcnow()
    base = night_base_date(config, now)
    tw = _np.compute_night_times(config.get_observatory(), base)
    sunset = tw.get("sunset")
    if not sunset:
        return None
    naut = tw.get("naut_dusk") or (sunset + timedelta(minutes=55))
    astro = tw.get("astro_dusk")
    lead = int(getattr(config, "arm_preconfig_lead_min", 30) or 30)
    pre = (astro - timedelta(minutes=lead)) if astro else naut
    margin = int(getattr(config, "dusk_flats_end_margin_min", 8) or 0)
    stop = min(naut, pre) - timedelta(minutes=max(0, margin))
    return {
        "sunset": sunset, "naut_dusk": naut, "preconfig": pre,
        "open": sunset - timedelta(minutes=int(getattr(
            config, "dusk_flats_lead_min", 90) or 90)),
        "start": sunset + timedelta(minutes=15),
        "osc_start": sunset + timedelta(minutes=int(getattr(
            config, "piggyback_dusk_flat_offset_min", 20) or 20)),
        "stop": stop,
        "last_dispatch": stop - timedelta(minutes=15),
        "night": base.strftime("%Y-%m-%d"),
    }


FLAT_SLOT_PREFIX = "FLATS "
WAIT_SAFE_STEP_S = 10   # the routine starts within 10 s of the roof reading safe


def flat_slot_items(config, slot: dict, n: int, *, osc: bool, gain: int,
                    offset: int, safety: bool, settle_s: int = 0) -> list:
    """One planned sky-flat set (a flat_plan slot) as NINA items: wait for
    the slot's start (local clock), then a run-once container bounded by
    the slot's stop (TimeCondition: a passed stop skips it, a set still
    running at the stop is cut there) and, with safety, the SafetyMonitor
    condition. Inside: an optional settle wait (the riding Piggy-600 lets
    the RC16 slew land), then NINA's SkyFlat with the plan's exposure
    bounds and attempts (a failed search is tried again until the stop)."""
    from photonscript.shared.models import FilterType
    from photonscript.scheduler.flat_plan import to_local
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _sky_flat, _safety_condition, _loop_once,
        _time_condition_at, _wait_for_time_at, _wait_for_timespan)
    st, sp = to_local(config, slot["start"]), to_local(config, slot["stop"])
    a0, a1 = slot.get("alt_window") or (None, None)
    kw = {"attempts": int(slot.get("attempts", 1)),
          "min_exp": float(slot.get("min_exp", 0.1)),
          "max_exp": float(slot.get("max_exp", 30.0))}
    sf = (_osc_sky_flat(n, gain, offset, **kw) if osc else
          _sky_flat(FilterType(slot["filter"]), n, gain, offset, **kw))
    inner = ([_wait_for_timespan(int(settle_s))] if settle_s else []) + [sf]
    alt = (f", sun {a0:+.1f}..{a1:+.1f}" if a0 is not None and a1 is not None else "")
    return [
        _wait_for_time_at(st.hour, st.minute),
        _seq_container(
            f"{FLAT_SLOT_PREFIX}{slot['filter']} {st:%H:%M}-{sp:%H:%M}{alt}",
            inner,
            conditions=([_safety_condition()] if safety else [])
            + [_loop_once(), _time_condition_at(sp.hour, sp.minute)]),
    ]


def generate_dusk_flats_json(config, only_filters: list[str] | None = None,
                             osc: bool = False, owns_mount: bool = True,
                             hold_for_osc: bool = False,
                             safety: bool | None = None,
                             now: datetime | None = None,
                             plan: dict | None = None) -> tuple:
    """Standalone dusk sky-flat run for this evening, scheduled by sun
    altitude (2026-10-24, flat_plan.py / sky_flat_model.py).

    RC16 (owns_mount): cool from flats_dusk_cool_lead_min before the first
    planned set (and at least that long before sunset), connect, wait for
    the roof (polled every WAIT_SAFE_STEP_S, bounded by the hard stop), then
    unpark, stop tracking (stars drift between frames, the master's median
    drops them), point at the flat spot opposite the sun (the plan's
    pointing: alt flats_point_alt_deg, sun az + 180) and shoot each planned
    filter in its window (flat_slot_items, in the plan's order: the
    darkening sky serves narrowband first, then R / G / B, then L). A filter
    whose window passed while the roof was closed is skipped by NINA (its
    stop has passed) and stays owed for the dawn. hold_for_osc: hold the
    pointing until the Piggy-600's set ends. Then park.
    flats_slew_before_safe unparks and points before the roof opens (off by
    default: a slew under a closed roof could foul it).

    OSC rig (osc=True, owns_mount=False): the Piggy-600 rides the RC16's
    mount; it cools, waits for its planned set and shoots one OSC set. With
    safety: after the set's start a bounded wait for the roof (until the
    set's stop), then the set under its own SafetyMonitor condition; the
    outer container has none (entered under a closed roof it would skip
    every set, 2026-10-25). No mount items.

    only_filters: None = all seven, a list (even empty) = just those. An
    empty list with hold_for_osc is the OSC-only evening (the RC16 points
    and holds for the riding Piggy-600, shooting nothing itself).
    plan: the flat plan to follow (default: planned now, ready now + 3 min).
    No closing push: NINA cannot tell whether a SkyFlat saved anything; the
    window report (dusk_flats_check.window_report) counts the frames.
    Returns (json_text, start_local_hhmm of the first planned set)."""
    import json as _json
    from datetime import timedelta
    from photonscript.scheduler import flat_plan as fp
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _make_typed, _pushover, _connect, _cool_camera_bounded,
        _slew_alt_az_exact, _unpark, _park, _set_tracking,
        _safety_condition, _loop_once, _time_condition_at, _wait_for_timespan,
        _wait_for_time_at, _annotation)

    t = dusk_flat_times(config, now)
    if not t:
        raise RuntimeError("could not compute sunset")
    if plan is None:
        wanted = (list(RC16_FLAT_ORDER) if only_filters is None
                  else [f for f in RC16_FLAT_ORDER if f in only_filters])
        ready = (now or datetime.utcnow()) + timedelta(minutes=3)
        plan = fp.plan(config, "dusk", t["night"], [] if osc else wanted,
                       osc=bool(osc or hold_for_osc), ready=ready)

    def loc(dt):
        return fp.to_local(config, dt)
    stop_local = loc(t["stop"])
    rig = "piggyback" if osc else "rc16"
    rp = plan["rigs"].get(rig) or {"slots": [], "skipped": {}, "count": 0}
    slots = rp["slots"]
    n = (int(getattr(config, "piggyback_flat_count",
                     getattr(config, "flat_count", 15)))
         if osc else int(getattr(config, "flat_count", 15)))
    first = slots[0]["start"] if slots else (plan.get("first_start") or t["start"])
    lead = int(getattr(config, "flats_dusk_cool_lead_min", 30) or 30)
    cool_at = loc(min(first, t["sunset"]) - timedelta(minutes=lead))
    _fg, _fo = (_pb_gain_offset(config) if osc
                else (config.default_gain, config.default_offset))
    if safety is None:
        safety = owns_mount
    early = bool(getattr(config, "flats_slew_before_safe", False))
    intro = ("dusk sky flats by sun altitude: " + fp.describe(config, plan)
             + f"; done by {stop_local:%H:%M}")
    slot_items = []
    for s in slots:
        si = flat_slot_items(config, s, n, osc=osc, gain=_fg, offset=_fo,
                             safety=bool(safety and not owns_mount),
                             settle_s=45 if osc else 0)
        if safety and not owns_mount:
            # 2026-10-25: the riding OSC set waits for the roof after its
            # start time, bounded by its stop (like the dawn set's
            # WAIT_SAFE_FOR_OSC_FLATS). Without it a SafetyMonitor condition
            # met under a closed roof skipped the whole set: 10-25 NINA #2
            # finished the cool at 18:05:03, read Unsafe, skipped the 18:44
            # OSC set and ended the run; the roof read safe 32 s later.
            sp = loc(s["stop"])
            si.insert(1, _seq_container(
                "WAIT_SAFE_FOR_OSC_FLATS", [_wait_for_timespan(WAIT_SAFE_STEP_S)],
                conditions=[_make_typed("NINA.Sequencer.Conditions.LoopWhileUnsafe, "
                                        "NINA.Sequencer"),
                            _time_condition_at(sp.hour, sp.minute)]))
        slot_items += si
    if not slot_items:
        slot_items = [_annotation(
            "no " + ("OSC" if osc else "RC16") + " set fits a dusk window "
            "tonight: " + ("; ".join(f"{f}: {w}" for f, w in rp["skipped"].items())
                           or "nothing owed"))]
    cap = [_time_condition_at(stop_local.hour, stop_local.minute), _loop_once()]
    if owns_mount:
        pt = plan.get("pointing") or fp.pointing(config, first)
        aim = [_unpark(), _set_tracking(5), _slew_alt_az_exact(pt["alt"], pt["az"])]
        sky = ([] if early else aim) + slot_items
        hold_until = plan.get("hold_until")
        if hold_for_osc and hold_until:
            hl = loc(hold_until)
            sky.append(_wait_for_time_at(hl.hour, hl.minute))
        wait_safe = _seq_container(
            "WAIT_SAFE_FOR_DUSK_FLATS", [_wait_for_timespan(WAIT_SAFE_STEP_S)],
            conditions=[_make_typed("NINA.Sequencer.Conditions.LoopWhileUnsafe, "
                                    "NINA.Sequencer"),
                        _time_condition_at(stop_local.hour, stop_local.minute)])
        items = [
            _pushover("Flats", intro),
            _connect("Safety Monitor"),
            _connect("Camera"),
            _wait_for_time_at(cool_at.hour, cool_at.minute),
            _cool_camera_bounded(config.camera_setpoint_c, 2.0, config),
        ] + ([] if osc else [_connect("Filter Wheel")]) + [
            _connect("Mount"),
        ] + (aim if early else []) + [
            wait_safe,
            _seq_container(
                f"DUSK_SKY_FLATS (until {stop_local:%H:%M}; skipped if unsafe: "
                "closed roof makes junk flats)", sky,
                conditions=[_safety_condition()] + cap),
            _park(),
        ]
    else:
        items = [
            _pushover("Flats", intro + "; piggyback rides the main mount"),
            _connect("Camera"),
            _wait_for_time_at(cool_at.hour, cool_at.minute),
            _cool_camera_bounded(config.camera_setpoint_c, 2.0, config),
            # no SafetyMonitor condition here: entered under a closed roof it
            # skipped every set (2026-10-25); each set waits for the roof and
            # carries its own condition (flat_slot_items)
            _seq_container(
                f"DUSK_SKY_FLATS_OSC (until {stop_local:%H:%M})", slot_items,
                conditions=cap),
        ]
    root = _seq_container(
        "PhotonScript_DuskFlats",
        [
            _seq_container("Start", [], container_type="NINA.Sequencer."
                           "Container.StartAreaContainer, NINA.Sequencer"),
            _seq_container("Targets", items, container_type="NINA.Sequencer."
                           "Container.TargetAreaContainer, NINA.Sequencer"),
            _seq_container("End", [], container_type="NINA.Sequencer."
                           "Container.EndAreaContainer, NINA.Sequencer"),
        ],
        container_type="NINA.Sequencer.Container.SequenceRootContainer, "
                       "NINA.Sequencer")
    from photonscript.scheduler.nina_sequence_json import link_parents
    return (_json.dumps(link_parents(root), indent=2),
            loc(first).strftime("%H:%M"))


def _osc_dark_blocks(config, dawn_provider="DawnProvider", dawn_offset=0,
                     gated=True, first=None, end_margin=False):
    """OSC dark blocks for the piggyback, capped by its own library quota
    (count_matching_darks keys off the piggyback config's library_dir + OSC
    gain/offset/setpoint). Each block exits on the per-exposure count, the time
    cap (dawn_provider), and — when ``gated`` — LoopWhileUnsafe clearing.

    ``gated=False`` drops the LoopWhileUnsafe guard so the darks fire even when
    NINA #2 can't see the safety monitor (the caller then caps the time window
    at dusk so they run in the roof-closed pre-dark window; frames that catch a
    just-opened roof are rejected by QA — accepted trade-off vs. no OSC darks)."""
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _make_typed, _time_condition)
    quota = int(getattr(config, "dark_target_count", 30))
    pb_gain, pb_offset = _pb_gain_offset(config)
    blocks = []
    # PS-122: same lengths and count as the Calibration owed view (PS-160:
    # plus the lengths the lights used). first: lengths to shoot first (the
    # closed-roof darks: tonight's light length), the rest keep their order.
    lengths = list(night_dark_exposures(config, "piggyback"))
    if first:
        lead = [e for e in lengths if any(abs(e - float(f)) < 0.5 for f in first)]
        lengths = lead + [e for e in lengths if e not in lead]
    for exp_s in lengths:
        try:
            need = dark_quota(config, "piggyback", exp_s)["need"]
        except Exception:  # noqa: BLE001
            need = quota
        if need == 0:
            continue
        # end_margin: the block ends one exposure before the provider time
        # so its last dark finishes by then (the closed-roof darks: by dawn)
        off = dawn_offset - (int(-(-float(exp_s) // 60)) if end_margin else 0)
        blocks.append(_seq_container(
            f"OSC DARKS_{exp_s:.0f}s (need {need} of {quota})",
            [_make_typed(
                "NINA.Sequencer.SequenceItem.Imaging.TakeExposure, "
                "NINA.Sequencer",
                ExposureTime=exp_s, Gain=pb_gain, Offset=pb_offset,
                Binning=_make_typed(
                    "NINA.Core.Model.Equipment.BinningMode, NINA.Core", X=1, Y=1),
                ImageType="DARK", ExposureCount=0, ErrorBehavior=0, Attempts=1)],
            conditions=(
                [_make_typed("NINA.Sequencer.Conditions.LoopWhileUnsafe, "
                             "NINA.Sequencer")] if gated else [])
                + [_time_condition(dawn_provider, off),
                   _make_typed("NINA.Sequencer.Conditions.LoopCondition, "
                               "NINA.Sequencer",
                               CompletedIterations=0, Iterations=need)]))
    return blocks


def _osc_closed_roof_darks(config, light_lengths=None,
                           name: str = OSC_CLOSED_ROOF_DARKS_NAME,
                           hold: bool = False) -> dict | None:
    """2026-10-14 (Jeremy: "we did have some closed roof tonight, it would
    have been nice to have gotten some of those 450 second subs in"): the
    companion's OSC darks while the roof is closed MID-NIGHT. Until now the
    companion filled its quota only before the light loop (OSC_DARKS_IF_UNSAFE
    at the night start), so a roof that closed after the lights began
    (2026-10-13 04:20 local, 1.6 h before dawn) left NINA #2 idle with 22
    450 s darks owed.

    The first item of every OSC_LIGHTS_UNTIL_DAWN pass, so it runs whenever
    a pass finds the roof closed: LoopWhileUnsafe (it never starts with the
    roof open and ends after the dark in progress once it reads safe: the
    pass then goes on to the usual wait-for-safe and resume hold, i.e. the
    lights take over again), a TimeCondition at astro dawn minus
    closed_roof_darks_min_left_min (no start with less left), run once per
    pass; inside the PS-160 cooler gate (calibration_darks_gated: darks
    only at the setpoint) and the owed blocks (_osc_dark_blocks: the night
    quota deficit per length, tonight's light lengths first, each block
    roof-gated and ending one exposure before astro dawn). No mount, cover,
    filter or guider instruction: the same frames as the trusted pre-light
    darks (the roof closed at night, PS-188 window unsafe-night; a Wanderer
    Cover, when enabled, is closed by the pass's close_if_unsafe first).
    None (nothing in the sequence) when closed_roof_darks is off, the PS-188
    window is manual without a cover, or nothing is owed at dispatch.

    name / hold (2026-10-16): the same container as
    OSC_DARKS_BEFORE_FIRST_LIGHTS inside WAIT_SAFE_FOR_FIRST_OSC_LIGHTS,
    with hold=True: DARKS_DONE_WAIT_SAFE after the blocks (see
    darks_done_hold)."""
    from photonscript.scheduler import flat_cover
    from photonscript.scheduler.calibration_filing import dark_capture_window
    from photonscript.scheduler.nina_sequence_json import (
        _make_typed, _seq_container, _time_condition, _loop_once)
    if str(getattr(config, "closed_roof_darks", "on") or "on").strip().lower() != "on":
        return None
    cover = flat_cover.enabled(config, "piggyback")
    if not cover and dark_capture_window(config) == "manual":
        return None
    first = list(light_lengths or [])
    if not first:
        first = [float(getattr(config, "piggyback_exposure_s", 120.0))]
    blocks = _osc_dark_blocks(config, *OSC_LIGHTS_DAWN, gated=True, first=first,
                              end_margin=True)
    if not blocks:
        return None
    try:
        left = int(float(getattr(config, "closed_roof_darks_min_left_min", 30.0)))
    except (TypeError, ValueError):
        left = 30
    setpoint = float(getattr(config, "camera_setpoint_c", 0.0))
    items = dark_gate_items(config, "piggyback", setpoint) + blocks
    if hold:
        items.append(darks_done_hold(*OSC_LIGHTS_DAWN))
    return _seq_container(
        name, items,
        conditions=[_make_typed("NINA.Sequencer.Conditions.LoopWhileUnsafe, "
                                "NINA.Sequencer"),
                    _time_condition(OSC_LIGHTS_DAWN[0], OSC_LIGHTS_DAWN[1] - max(0, left)),
                    _loop_once()])


def darks_done_hold(provider: str, minutes_offset: int = 0) -> dict:
    """2026-10-16: the last item of a darks container inside a retry loop
    (_wait_safe_until lead): once the owed set is done, wait here (bounded
    by the provider time) until safe, so the loop does not reset the blocks
    and shoot the set again while the roof stays closed. A cooler-gate skip
    never reaches it (the skip ends the container first), so the loop
    gates again on its next pass."""
    return _wait_safe_until(provider, minutes_offset, name=DARKS_DONE_HOLD_NAME)


def bias_at_setpoint_block(config, rig: str, setpoint: float) -> dict:
    """PS-182: the BIAS_AT_SETPOINT container a night sequence carries when
    the rig has no usable bias: the cooler gate (dark_gate_items: skip mode
    skips the bias when the sensor is off its setpoint) then 50 x 0.001 s
    at the rig's gain / offset, run once, any roof state."""
    from photonscript.scheduler.calibration_plan import BIAS_COUNT
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _make_typed, _loop_once)
    if rig == "rc16":
        gain, offset = int(config.default_gain), int(config.default_offset)
    else:
        gain, offset = _pb_gain_offset(config)
    shots = _seq_container(f"{BIAS_COUNT} bias", [_make_typed(
        "NINA.Sequencer.SequenceItem.Imaging.TakeExposure, NINA.Sequencer",
        ExposureTime=0.001, Gain=gain, Offset=offset,
        Binning=_make_typed("NINA.Core.Model.Equipment.BinningMode, NINA.Core",
                            X=1, Y=1),
        ImageType="BIAS", ExposureCount=0, ErrorBehavior=0, Attempts=1)],
        conditions=[_make_typed(
            "NINA.Sequencer.Conditions.LoopCondition, NINA.Sequencer",
            CompletedIterations=0, Iterations=BIAS_COUNT)])
    return _seq_container(
        "BIAS_AT_SETPOINT" if rig == "rc16" else "OSC_BIAS_AT_SETPOINT",
        dark_gate_items(config, rig, setpoint, "bias") + [shots],
        conditions=[_loop_once()])


def dark_gate_items(config, rig: str, setpoint: float, label: str = "darks") -> list:
    """PS-160: the PS-61 cooler gate in front of a rig's night darks, so a
    bounded cool that timed out (PS-154) never yields off-setpoint darks:
    skip mode skips the dark container, warn alerts. [] when
    calibration_darks_gated is off or the gate is not carried (mode off,
    script missing here)."""
    if not getattr(config, "calibration_darks_gated", True):
        return []
    from photonscript.scheduler.nina_sequence_json import (_cooler_gate,
                                                           _cooler_gate_spec)
    gate = _cooler_gate_spec(config, float(setpoint))
    return [_cooler_gate(gate, rig, label)] if gate else []


def _wait_safe_until(provider: str, minutes_offset: int = 0,
                     name: str = "WAIT_SAFE_OR_TIME", step_s: int = 30,
                     lead: list | None = None) -> dict:
    """Bounded WaitUntilSafe: loop a short WaitForTimeSpan while the roof is
    UNSAFE and the provider time has not passed, so it exits on safe OR time.

    The core WaitUntilSafe has no timeout, and a parent TimeCondition does not
    pull a running instruction out: on 2026-09-26 the roof closed for clouds at
    11:39Z and the companion sat in the light loop's WaitUntilSafe until NINA #2
    was restarted at 13:04Z, never reaching its dawn flats (PS-36). Same
    LoopWhileUnsafe + TimeCondition pattern the RC16 uses for its unsafe darks.
    Skipped outright (no wait) when the roof is already safe.

    lead (2026-10-16): items run first on every pass, before the step wait:
    a darks container (darks_done_hold) makes this a "take the owed darks
    while unsafe, else wait" loop. A cooler-gate skip ends the darks
    container for that pass only, so the next pass (one step later) gates
    again; a finished set holds in its DARKS_DONE_WAIT_SAFE until safe, so
    the loop never shoots the set twice in one closed-roof spell."""
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _make_typed, _time_condition, _wait_for_timespan)
    return _seq_container(
        name, [*(lead or []), _wait_for_timespan(step_s)],
        conditions=[_make_typed("NINA.Sequencer.Conditions.LoopWhileUnsafe, "
                                "NINA.Sequencer"),
                    _time_condition(provider, minutes_offset)])


def _osc_af_triggers(config) -> list:
    """Refocus triggers for the OSC light loop (PS-68), same NINA trigger JSON
    as the RC16 target containers: focuser-temperature change, HFR rise over
    the post-AF baseline, and a periodic AF. The periodic AF stands in for
    "after meridian flip" (NINA #2 has no mount, so it can't see the RC16's
    flip) and repairs a bad AF, which the HFR trigger can't: it baselines on
    the last AF (2026-09-26: after a 7-min gap in OSC subs, likely an AF, that
    overlapped the RC16's 04:00Z target change, the OSC sat near 6 px HFR for
    five hours).

    PS-241: every trigger's runner is _osc_af_runner: RunAutofocus with
    Attempts 1 (Hocus Focus re-tries once inside a run), behind the
    back-off gate when it is on (scheduler/piggy_af_backoff.py). NINA's AF
    triggers all measure from the last SUCCESSFUL AF, so without the gate a
    failed AF re-ran after every sub (2026-11-04: ~9 min of AF per 3 min
    sub, ~40 subs lost)."""
    from photonscript.scheduler.af_policy import hfr_trigger
    from photonscript.scheduler.nina_sequence_json import (
        _autofocus_hfr_trigger, _autofocus_temp_trigger, _autofocus_time_trigger)
    temp_c = float(getattr(config, "piggyback_af_temp_change_c", 1.5))
    hfr = hfr_trigger(config, "piggyback")   # 10% over 4 subs by default
    every_min = int(getattr(config, "piggyback_af_interval_min", 60))
    trig = [_autofocus_temp_trigger(temp_c, _osc_af_runner(config, "temp")),
            _autofocus_hfr_trigger(hfr["pct"], hfr["samples"],
                                   _osc_af_runner(config, "hfr"))]
    if every_min > 0:
        trig.append(_autofocus_time_trigger(every_min,
                                            _osc_af_runner(config, "time")))
    return trig


def _osc_af_runner(config, trigger: str) -> list:
    """PS-241: what a Piggy-600 AF trigger runs. [RunAutofocus (Attempts 1)]
    or, with the back-off gate (piggy_af_backoff.gate_script), one small
    container [gate, RunAutofocus] whose gate (ErrorBehavior 1) skips the
    AF while the back-off after a failed AF holds; the light loop goes on."""
    from photonscript.scheduler import piggy_af_backoff as bo
    from photonscript.scheduler.nina_sequence_json import (
        _autofocus, _external_script, _seq_container)
    af = _autofocus()
    af["Attempts"] = bo.TRIGGER_AF_ATTEMPTS
    try:
        script = bo.gate_script(config)
    except Exception:  # noqa: BLE001
        script = None
    if not script:
        return [af]
    gate = _external_script(script, bo.script_args(trigger))
    gate["ErrorBehavior"] = bo.GATE_ERROR_BEHAVIOR
    return [_seq_container(bo.container_name(trigger), [gate, af])]


def _osc_light_loop(config, segments: list | None = None) -> dict:
    """Dumb OSC light loop for the piggyback (§4.3 DUAL_RIG): shoot continuous
    OSC lights while the roof is safe, until astro dawn (PS-175), resilient to cloud
    gaps. No slew/center/dither/guide (those belong to the RC16); the
    piggyback just rides the mount at its fixed offset. Exposure defaults to
    piggyback_exposure_s (120 s OSC — the piggyback is background-limited in
    seconds at 1.29"/px, so 120 s is set by star saturation, not read noise;
    see DUAL_RIG §4.5).

    Each pass of OSC_LIGHTS_UNTIL_DAWN: a BOUNDED wait for safe (exits at
    nautical dawn even if the roof stays shut), the resume hold (PS-25), a
    second bounded wait for safe, then a safety-gated, run-once image pass
    (seed + AF, then lights until unsafe or dawn). A closed roof at dawn
    therefore falls through to the dawn-flat step instead of wedging (PS-36).
    Refocus triggers: _osc_af_triggers (PS-68).

    Resume hold (PS-25): NINA #1 resumes only after safety_confirm_seconds of
    continuous safe, then unparks, slews, focuses and centers. NINA #2 used to
    go straight to AF and lights on a single safe poll, so on a flapping
    monitor it focused and shot while the mount was parked or moving. It now
    mirrors NINA #1 (wait safe, hold, wait safe) with a longer hold of
    safety_confirm_seconds + piggyback_resume_grace_s. The hold is short
    WaitForTimeSpan steps under a nautical-dawn TimeCondition, so it can not
    push the OSC past dawn or delay the dawn flats. The "roof open" Pushover
    is not in here (it would fire on every pass): see _osc_roof_open_notice.

    PS-61 cooler gate: when on (nina_sequence_json._cooler_gate_spec), the
    image pass starts with the cooler-gate ExternalScript. A SKIP (sensor
    still off setpoint after the timeout) interrupts the image pass, and
    OSC_LIGHTS_UNTIL_DAWN loops back through the waits and the resume hold
    to gate again, so the OSC never shoots off its setpoint and never wedges.

    PS-27 settle gate: when on (_osc_settle_gate), the settle-gate
    ExternalScript runs right before the light loop and right after every
    OSC light, so each light starts only after it, which holds (at most
    piggyback_settle_timeout_s) while the RC16 mount slews, has just moved,
    or PHD2 settles, so a sub starts on a still mount. ErrorBehavior 0 and
    the script always exits 0: it can delay a Piggy-600 light, never skip
    one, and never touches NINA #1.

    PS-149 pace: every pass ends with an unconditional
    WaitForTimeSpan(OSC_PASS_PACE_S). All other items of the pass are
    conditioned containers, and NINA re-checks the loop's TimeCondition after
    a pass with no next item (0 s), so in the last 30 s before nautical dawn
    every child was a no-op and the loop spun thousands of passes a second
    (NINA #2, 2026-10-06 06:20). The pace makes each pass cost 30 s, and near
    dawn the TimeCondition sees the 30 s item and ends the loop.

    segments (Piggy core 2026-10-14, scheduler/piggy_length.py): two or
    more [{exp_s, until_utc}] = one OSC_LIGHT_LOOP per Piggy length, in
    order, each until its RC16 handoff (the last until astro dawn). None or
    one segment: the single loop at piggyback_exposure_s, as before.

    Piggy HDR (2026-10-28): a segment with "hdr" {short_s, fraction} (one
    such segment is enough to take this path) gets a flat loop body of
    n_main main lights then n_short short lights (piggy_length.hdr_block,
    about piggyback_hdr_block_min minutes of main subs per block), each
    light followed by the settle gate as usual, so the short set shares the
    main set's conditions all night. The shorts are ordinary LIGHT frames
    at their own ExposureTime: the Library, star QA and integrate group
    them by exposure (osc_hdr: a separate master)."""
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _make_typed, _autofocus, _move_focuser,
        _safety_condition, _time_condition, _loop_once, _cooler_gate,
        _cooler_gate_spec, _wait_for_timespan)
    exp_s = float(getattr(config, "piggyback_exposure_s", 120.0))
    gain = int(getattr(config, "piggyback_default_gain", 100))
    offset = int(getattr(config, "piggyback_default_offset", 256))
    # Seed the OSC's OWN focuser to a known-good absolute position before the
    # first AF so it starts near focus, instead of AF failing to build an HFR
    # curve from a wild start and the rig imaging soft for hours (2026-09-20).
    # This is a different EAF than the RC16's, so the RC16 focus_seeds table
    # can't be reused. piggyback_seed_for() self-harvests the last few nights'
    # sharp OSC frames and falls back to the static piggyback_focus_seed; 0 =
    # disabled (no history yet and no static seed set).
    from photonscript.scheduler.piggyback_focus import piggyback_seed_for
    focus_seed = piggyback_seed_for(config)
    pre_af = [_move_focuser(focus_seed)] if focus_seed > 0 else []
    def take_of(s):
        return _make_typed(
            "NINA.Sequencer.SequenceItem.Imaging.TakeExposure, NINA.Sequencer",
            ExposureTime=s, Gain=gain, Offset=offset,
            Binning=_make_typed("NINA.Core.Model.Equipment.BinningMode, NINA.Core",
                                X=1, Y=1),
            ImageType="LIGHT", ExposureCount=0, ErrorBehavior=0, Attempts=1)
    dawn = OSC_LIGHTS_DAWN   # PS-175: astro dawn (was nautical dawn)
    # Inner loop: repeat exposures WHILE safe and before dawn (checked between
    # exposures, so the loop ends on its own at dawn); triggers refocus.
    # PS-27: the settle gate sits AFTER each light (and once before the
    # loop, below), so every light still starts on a still mount, while the
    # loop's dawn TimeCondition sees the TakeExposure as the next item: with
    # the gate first, the 0 s gate would pass the dawn check and the loop
    # would spin gate, gate, gate through the last exposure-length of night.
    settle = _osc_settle_gate(config)

    def body_of(s, sg, hdr):
        """[light, gate] once, or the HDR block (n_main mains, n_short
        shorts, each with its gate)."""
        if not hdr:
            return [take_of(s), *sg]
        from photonscript.scheduler.piggy_length import hdr_block
        n_main, n_short = hdr_block(
            s, float(hdr["short_s"]), float(hdr["fraction"]),
            float(getattr(config, "piggyback_hdr_block_min", 20.0) or 20.0))
        out = []
        for _ in range(n_main):
            out += [take_of(s), *sg]
        for _ in range(n_short):
            out += [take_of(float(hdr["short_s"])), *sg]
        return out

    if segments and (len(segments) > 1 or segments[0].get("hdr")):
        # Piggy core 2026-10-14 (scheduler/piggy_length.py): one light loop
        # per run of equal Piggy lengths, in the RC16 target order, each
        # ending at the RC16 handoff of its last target (the PS-180 clock
        # time NINA #1 uses too), the last at astro dawn. Every loop has the
        # same name, guards, AF triggers and settle gates as the single loop
        # (lint and split_guard find each one); a loop whose time has passed
        # (a re-entry after an unsafe spell) is skipped by NINA.
        from photonscript.scheduler.nina_sequence_json import _time_condition_at
        from photonscript.shared.localtime import to_local
        inner_items = []
        for k, seg in enumerate(segments):
            s = float(seg["exp_s"])
            sg = _osc_settle_gate(config, s)
            conds = [_safety_condition(), _time_condition(*dawn)]
            until = seg.get("until_utc")
            if until is not None and k < len(segments) - 1:
                tl = to_local(config, until)
                conds.insert(1, _time_condition_at(tl.hour, tl.minute))
            if k:
                inner_items += sg      # PS-27: a gate right before each loop
            inner_items.append(_seq_container(
                OSC_LIGHT_LOOP_NAME, body_of(s, sg, seg.get("hdr")), conditions=conds,
                triggers=_osc_af_triggers(config)))
        exp_s = float(segments[0]["exp_s"])
        settle = _osc_settle_gate(config, exp_s)
    else:
        inner_items = [_seq_container(
            OSC_LIGHT_LOOP_NAME, [take_of(exp_s), *settle],
            conditions=[_safety_condition(), _time_condition(*dawn)],
            triggers=_osc_af_triggers(config))]
    # config is the Piggy-600 view (rig_config), so camera_setpoint_c is the
    # piggyback setpoint the Start area cooled to
    gate = _cooler_gate_spec(config, float(getattr(config, "camera_setpoint_c", 0.0)))
    gate_items = [_cooler_gate(gate, "piggyback", "OSC lights")] if gate else []
    # PS-189: with the Wanderer Cover, each image pass opens it and the cover
    # gate verifies Open (both skip the pass on failure), and each loop pass
    # first closes it while the roof reads unsafe
    from photonscript.scheduler import flat_cover
    cover_on = flat_cover.enabled(config, "piggyback")
    cover_open = flat_cover.open_items(config, "piggyback",
                                       f"OSC {exp_s:g}s") if cover_on else []
    cover_close = [flat_cover.close_if_unsafe()] if cover_on else []
    # PS-25 (2026-10-12): first in every image pass (so after every resume
    # hold), wait until NINA #1 exposes again before the OSC AF and lights
    image_pass = _seq_container(
        OSC_IMAGE_PASS_NAME,
        [*_osc_resume_gate(config), *cover_open, *gate_items, *pre_af,
         _autofocus(), *settle, *inner_items],
        conditions=[_safety_condition(), _loop_once(), _time_condition(*dawn)])
    # 2026-10-14: a mid-night closed roof fills the owed darks first
    lengths = light_lengths_of(segments) or [exp_s]
    crd = _osc_closed_roof_darks(config, lengths)
    return _seq_container(
        OSC_LIGHTS_UNTIL_DAWN_NAME,
        [*cover_close,
         *([crd] if crd is not None else []),
         _wait_safe_until(*dawn, name="WAIT_SAFE_OR_ASTRO_DAWN"),
         _osc_resume_hold(config, *dawn),
         _wait_safe_until(*dawn, name=OSC_WAIT_SAFE_CONFIRM_NAME),
         image_pass,
         _wait_for_timespan(OSC_PASS_PACE_S)],   # PS-149 pace
        conditions=[_time_condition(*dawn)])


def light_lengths_of(segments) -> list[float]:
    """Every light length the segments shoot (main and HDR short), in
    order, once each; [] for no segments."""
    out: list[float] = []
    for x in segments or []:
        for e in [x.get("exp_s"), (x.get("hdr") or {}).get("short_s")]:
            if e and not any(abs(float(e) - o) < 0.5 for o in out):
                out.append(float(e))
    return out


def segments_label(segments) -> str:
    """'120/450s', with an HDR short set as '120+15s'."""
    parts = []
    for x in segments or []:
        p = f"{float(x['exp_s']):g}"
        if x.get("hdr"):
            p += f"+{float(x['hdr']['short_s']):g}"
        parts.append(p)
    return "/".join(parts) + "s"


def _osc_settle_gate(config, exp_s: float | None = None) -> list:
    """PS-27: [the settle-gate ExternalScript] when the gate is on and its
    script exists on this machine, else []. ErrorBehavior 0, Attempts 1.
    exp_s labels it (default piggyback_exposure_s)."""
    from photonscript.scheduler.nina_sequence_json import _external_script
    from photonscript.scheduler.split_guard import gate_script
    path = gate_script(config)
    if not path:
        return []
    if exp_s is None:
        exp_s = float(getattr(config, "piggyback_exposure_s", 120.0))
    return [_external_script(path, f"--label=\"OSC {exp_s:g}s\"")]


def _osc_resume_gate(config) -> list:
    """PS-25: [the settle-gate ExternalScript with --resume] when the resume
    gate and the settle gate are on and the script exists here, else [].
    It holds (split_guard.run_resume_gate) until NINA #1 is in an exposure
    item again, at most piggyback_resume_wait_max_s, so the OSC AF and
    first light wait out the RC16's whole resume (2026-10-10: the 420 s hold
    ended 6.6 min before the RC16's first light, inside its 8 min center).
    It runs at the top of every image pass, i.e. after every resume hold;
    on a pass where the RC16 is already exposing it returns at once.
    ErrorBehavior 0 like the settle gate: it can delay, never skip."""
    from photonscript.scheduler.nina_sequence_json import _external_script
    from photonscript.scheduler.split_guard import gate_script, resume_gate_enabled
    path = gate_script(config)
    if not path or not resume_gate_enabled(config):
        return []
    return [_external_script(path, '--label="OSC resume" --resume')]


def _osc_settle_gate_missing_notice(config) -> list:
    """Gate on but no script here: say so in the sequence (lint warns too)."""
    from photonscript.scheduler.nina_sequence_json import _annotation
    from photonscript.scheduler.split_guard import gate_enabled, gate_script
    if not gate_enabled(config) or gate_script(config):
        return []
    path = str(getattr(config, "piggyback_settle_script", "") or "")
    return [_annotation(f"settle gate OFF tonight: script {path or '(unset)'} "
                        "not found, so OSC lights do not wait for a still "
                        "mount (PS-27)")]


def _osc_resume_hold_seconds(config) -> int:
    """NINA #2's post-safe hold (PS-25): NINA #1's confirm hold plus a grace
    for its unpark, slew, AF and center."""
    return (max(0, int(getattr(config, "safety_confirm_seconds", 120)))
            + max(0, int(getattr(config, "piggyback_resume_grace_s", 300))))


def _osc_resume_hold(config, provider: str, minutes_offset: int = 0,
                     step_s: int = 30) -> dict:
    """The PS-25 resume hold as LoopCondition(n) x WaitForTimeSpan(step_s)
    under a TimeCondition, so it ends at the provider time (nautical dawn)
    within one step instead of overrunning it (a parent TimeCondition does not
    pull a running WaitForTimeSpan out). NINA resets the loop counter when the
    parent loops, so every safe re-entry gets the full hold."""
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _make_typed, _time_condition, _wait_for_timespan)
    total = _osc_resume_hold_seconds(config)
    steps = -(-total // step_s)  # ceil
    return _seq_container(
        f"{OSC_RESUME_HOLD_NAME}_{total}s",
        [_wait_for_timespan(step_s)],
        conditions=[_make_typed("NINA.Sequencer.Conditions.LoopCondition, "
                                "NINA.Sequencer",
                                CompletedIterations=0, Iterations=steps),
                    _time_condition(provider, minutes_offset)])


def _osc_roof_open_notice(config, label: str | None = None,
                          light_lengths=None) -> list:
    """The "roof open, OSC lights" Pushover, once per night (PS-25). It sits
    before OSC_LIGHTS_UNTIL_DAWN, not inside it, because that container loops
    and resets its children on every safe re-entry. A bounded wait for safe
    (exits at nautical dawn), then a run-once notice that is skipped if the
    roof is still closed at dawn.

    2026-10-16: the wait takes the owed darks while the roof is closed
    (OSC_DARKS_BEFORE_FIRST_LIGHTS, the closed-roof darks with a
    DARKS_DONE_WAIT_SAFE hold), so a night that never opens is no longer a
    night with no darks: NINA #2 sat in this wait from 21:08 to dawn with
    22 x 450 s owed. It exits to the notice and the light loop as soon as
    the roof reads safe (the LoopWhileUnsafe watchdogs interrupt the dark
    in progress, as in OSC_CLOSED_ROOF_DARKS)."""
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _safety_condition, _time_condition, _loop_once,
        _pushover)
    exp_s = float(getattr(config, "piggyback_exposure_s", 120.0))
    label = label or f"{exp_s:g}s"
    hold = _osc_resume_hold_seconds(config)
    dawn = OSC_LIGHTS_DAWN
    if not light_lengths:
        light_lengths = [exp_s]
    darks = _osc_closed_roof_darks(config, light_lengths,
                                   name=OSC_FIRST_LIGHTS_DARKS_NAME, hold=True)
    return [
        _wait_safe_until(*dawn, name=OSC_WAIT_FIRST_LIGHTS_NAME,
                         lead=[darks] if darks is not None else None),
        _seq_container(
            OSC_ROOF_OPEN_NOTICE_NAME,
            [_pushover("Piggyback", f"roof open: OSC lights {label} until "
                       f"astro dawn, after a {hold} s resume hold")],
            conditions=[_safety_condition(), _loop_once(),
                        _time_condition(*dawn)]),
    ]


def _osc_wait_astro_dusk() -> dict:
    """PS-175: hold the first OSC light until astro dusk. One WaitForTime
    (a fixed time, so bounded; it returns at once when armed after dusk) in a
    run-once container, before the roof-open notice and the light loop."""
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _wait_for_provider)
    return _seq_container(OSC_WAIT_DUSK_NAME,
                          [_wait_for_provider(*OSC_LIGHTS_DUSK)])


DAWN_FLAT_END_MARGIN_MIN = 3   # the armer's backstop waits this long past the flats


def dawn_flat_attempts(config) -> int:
    """2026-10-24: tries per dawn SkyFlat set (dawn_flat_attempts, at least
    1). NINA's SkyFlat gives up "sky is too dim" once its search hits its
    max short of the band; at dawn the sky doubles in ~3-4 min, so a retry
    finds the exposure a single try missed (10-08 / 10-13 / 10-15: every
    RC16 and OSC set failed once and saved nothing). Each set is also cut
    at its plan stop, so retries never run past the window."""
    try:
        return max(1, int(getattr(config, "dawn_flat_attempts", 4) or 1))
    except (TypeError, ValueError):
        return 1


def dawn_flat_plan(config, rc16_filters, osc: bool, now: datetime | None = None,
                   night: str | None = None) -> dict:
    """This coming (or current) morning's flat plan (flat_plan.plan, phase
    dawn) for the night in progress: RC16 rc16_filters, the Piggy-600 OSC
    set when osc."""
    from photonscript.scheduler import flat_plan as fp
    from photonscript.shared.localtime import night_base_date
    night = night or night_base_date(config, now or datetime.utcnow()).strftime("%Y-%m-%d")
    return fp.plan(config, "dawn", night, list(rc16_filters or []), osc=bool(osc))


def flats_covered(config, rig: str, now: datetime | None = None) -> set[str]:
    """Filters (RC16) / {"OSC"} (Piggy-600) whose set the last twilight
    window of this night already shot (2026-10-24): the newest set dated
    today in the library (flats_shot_today), or at least flats_min_saved
    frames counted in tonight's dusk window (the dusk frames are not filed
    until the dawn sweep). The other window does not shoot them again."""
    out: set[str] = set()
    if rig == "rc16":
        out |= flats_shot_today(config)
    else:
        try:
            st = piggyback_flat_status(config)
            if st.get("shot_today") and not st.get("owed"):
                out.add("OSC")
        except Exception:  # noqa: BLE001
            pass
    try:
        from photonscript.scheduler.dusk_flats_check import window_counts
        from photonscript.shared.localtime import night_base_date
        night = night_base_date(config, now or datetime.utcnow()).strftime("%Y-%m-%d")
        need = int(getattr(config, "flats_min_saved", 10) or 1)
        counts = (window_counts(config, night, "dusk") or {}).get(rig) or {}
        out |= {f for f, k in counts.items() if k >= need}
    except Exception:  # noqa: BLE001 - never block a set on this
        logger.warning("flats covered: dusk count unavailable", exc_info=True)
    return out


def osc_dawn_wanted(config) -> bool:
    """Does the companion shoot an OSC dawn sky-flat set tonight? Piggyback
    on and calibrating on arm, no cover panel (PS-189 panel flats instead),
    flats_when not dusk, and (flats_when both) not already covered by this
    evening's dusk set (flats_covered) unless the owed view still owes it."""
    if not (getattr(config, "piggyback_enabled", False)
            and getattr(config, "piggyback_calibrate_on_arm", True)):
        return False
    try:
        from photonscript.scheduler import flat_cover
        if flat_cover.enabled(config, "piggyback"):
            return False
    except Exception:  # noqa: BLE001
        pass
    when = flats_when(config)
    if when == "dusk":
        return False
    if when == "both":
        try:
            if "OSC" in flats_covered(config, "piggyback"):
                return False
        except Exception:  # noqa: BLE001 - keep the dawn set
            return True
    return True


def generate_piggyback_companion_json(config, has_safety: bool = False,
                                      with_lights: bool = False,
                                      osc_segments: list | None = None,
                                      dawn_flats: bool = True) -> str:
    """A full-night companion for the piggyback (NINA #2), meant to
    be dispatched alongside the RC16 armed sequence so ONE arm covers both
    scopes' calibration.

    The piggyback owns only its camera + focuser and rides the RC16 mount, so
    this sequence never slews, unparks or parks. It:
      * cools the OSC camera ~cool_lead before astro dark,
      * (has_safety) fills OSC darks to quota + a 50-bias top-up while the roof
        is CLOSED (LoopWhileUnsafe) — needs the SHARED safety monitor connected
        in the NINA #2 profile, since NINA #2 can't otherwise tell roof state,
      * at its planned dawn window (2026-10-24, flat_plan.py: the sun
        altitude at which the Piggy-600's sky fills the histogram in
        flats_target_exposure_min_s .. _max_s) shoots one OSC sky-flat set
        of piggyback_flat_count at the OSC gain/offset, then warms. With the
        safety monitor the set waits (bounded) for safe until its planned
        stop and is skipped, not wedged, if the roof stays closed. The
        armer's dawn shutdown waits for the plan's end (PS-36).

    has_safety=False (no safety monitor on NINA #2): darks/bias fire ungated
    (time-capped at dusk) with an annotation, and the dawn flats fire
    time-gated only. Returns the sequence JSON text.

    osc_segments (Piggy core 2026-10-14): the per-target Piggy lengths of
    tonight (piggy_length.companion_kwargs); two or more = one light loop
    per length until its RC16 handoff. A single length goes in through
    config.piggyback_exposure_s instead, unless it carries an HDR short set
    (Piggy HDR 2026-10-28: segment "hdr", see _osc_light_loop).

    dawn_flats (2026-10-21): False leaves out the OSC dawn sky flats (the
    armer passes False with flats_when=both when this evening's dusk flats
    already shot a set); flats_when=dusk leaves them out too. The PS-189
    cover panel flats are not sky flats and stay.
    """
    import json as _json
    from photonscript.scheduler.nina_sequence_json import (
        _seq_container, _make_typed, _pushover, _connect, _cool_camera_bounded,
        _warm_camera, _dew_heater, _wait_for_provider, _wait_for_timespan,
        _annotation, _safety_condition, _loop_once)

    # OSC flats count is its own knob (PS-36: 20-30 wanted; flat_count is the
    # RC16's per-filter count).
    n = int(getattr(config, "piggyback_flat_count",
                    getattr(config, "flat_count", 15)))
    cool_lead = int(getattr(config, "cool_lead_minutes", 30))
    setpoint = float(getattr(config, "camera_setpoint_c", 0.0))

    # PS-189: the Wanderer Cover V4-EC (flat_cover.py): closed for the darks,
    # opened (and verified) for lights, panel flats at astro dawn
    from photonscript.scheduler import flat_cover
    cover = flat_cover.enabled(config, "piggyback")
    start_items = [
        _pushover("Piggyback", "piggyback armed: cools the OSC camera, "
                  + ("fills darks/bias with the cover closed, " if cover
                     else "fills darks/bias while the roof is closed, " if has_safety
                     else "fills darks/bias (unconditional, no safety monitor), ")
                  + ("shoots OSC lights while the roof is open, "
                     if (with_lights and has_safety) else "")
                  + ("then shoots OSC panel flats at astro dawn and closes the "
                     "cover. " if cover else "then shoots OSC dawn flats. ")
                  + "No mount control, rides the RC16."),
        _connect("Camera"),
        _dew_heater(True),
    ]
    if cover:
        start_items += flat_cover.start_items()
    if has_safety:
        start_items.append(_connect("Safety Monitor"))
    start_items += [
        _wait_for_provider("DuskProvider", -cool_lead),
        _cool_camera_bounded(setpoint, 2.0, config),   # PS-154
    ]

    target_items = []
    # Gate roof-closed capture on the safety monitor when NINA #2 has it. Without
    # it, fire darks/bias ANYWAY (Jeremy's call 2026-09-25): the OSC otherwise
    # ends up with zero matching calibration. Ungated darks are time-capped at
    # astro dusk so they run in the roof-closed pre-dark window; any frame that
    # catches a just-opened roof is rejected by QA. Bias is 0.001s (light-safe).
    # PS-189: a closed cover is light-tight whatever the roof does, so the
    # darks need no roof gate; they end at astro dusk on a lights night
    # (the light loop opens the cover), else at astro dawn.
    gated = has_safety and not cover
    if cover:
        dark_cap = "DuskProvider" if (with_lights and has_safety) else "DawnProvider"
        dark_tag = "_COVER_CLOSED"
    else:
        dark_cap = "DawnProvider" if gated else "DuskProvider"
        dark_tag = "_IF_UNSAFE" if gated else "_UNCONDITIONAL"
    if not gated and not cover:
        target_items.append(_annotation(
            "OSC darks/bias running UNCONDITIONALLY: NINA #2 can't see the safety "
            "monitor, so these are time-capped at dusk instead of roof-gated. Add "
            "the shared safety monitor to the NINA #2 profile to roof-gate them."))
    dark_blocks = _osc_dark_blocks(
        config, dawn_provider=dark_cap, dawn_offset=0, gated=gated)
    # PS-188: piggyback_dark_capture_window manual = no companion darks (the
    # dome leaks daylight and the OSC has no shutter: lens cap + capture job).
    # PS-189: with the Wanderer Cover enabled the darks run with the cover
    # closed, which is light-tight whatever the dome does, so they run
    # regardless of the PS-188 window; with the cover off the window applies.
    from photonscript.scheduler.calibration_filing import dark_capture_window
    if dark_blocks and not cover and dark_capture_window(config) == "manual":
        dark_blocks = []
        target_items.append(_annotation(
            "OSC darks OFF tonight: piggyback_dark_capture_window is manual "
            "(cap the lens and start a capture job for the owed lengths)"))
    # 2026-10-16: on a lights night with the roof gate, the night-start darks
    # run inside a retry loop (WAIT_SAFE_WITH_OSC_DARKS). NINA #2 armed at
    # 20:45 after a stop: the bounded cool had failed (sensor 35 C), the
    # cooler gate skipped OSC_DARKS_IF_UNSAFE at 21:08 after its 20 min, and
    # nothing gated again, so the closed-roof night shot no darks. Now a skip
    # ends one try and the loop gates again 30 s later; a finished set (and
    # the bias, moved inside so it still runs after the darks) holds in
    # DARKS_DONE_WAIT_SAFE until safe, so the set is not shot twice.
    retry_darks = None
    if dark_blocks:
        _dark_conds = ([_make_typed(
            "NINA.Sequencer.Conditions.LoopWhileUnsafe, NINA.Sequencer")]
            if gated else [])
        _dark_conds.append(_make_typed(
            "NINA.Sequencer.Conditions.LoopCondition, NINA.Sequencer",
            CompletedIterations=0, Iterations=1))
        _dark_items = dark_gate_items(config, "piggyback", setpoint) + dark_blocks
        if gated and with_lights:
            retry_darks = (_dark_items, _dark_conds)
        else:
            target_items.append(_seq_container(
                "OSC_DARKS" + dark_tag, _dark_items, conditions=_dark_conds))
    # bias top-up only when due (bias barely ages)
    _bias_refresh_days = int(getattr(config, "bias_refresh_days", 60))
    try:
        _bias_age = days_since_last_bias(config, rig="piggyback")
    except Exception:  # noqa: BLE001
        _bias_age = None
    _bias_due = (_bias_refresh_days <= 0 or _bias_age is None
                 or _bias_age >= _bias_refresh_days)
    if _bias_age is None and getattr(config, "calibration_bias_when_missing", True):
        # PS-182: no usable OSC bias at all: one set at the setpoint first,
        # whatever the roof (1 ms is light-safe), behind the cooler gate
        target_items.insert(0, bias_at_setpoint_block(config, "piggyback", setpoint))
    elif _bias_due:
        _bias_conds = ([_make_typed(
            "NINA.Sequencer.Conditions.LoopWhileUnsafe, NINA.Sequencer")]
            if gated else [])
        _bias_conds.append(_make_typed(
            "NINA.Sequencer.Conditions.LoopCondition, NINA.Sequencer",
            CompletedIterations=0, Iterations=1))
        (retry_darks[0] if retry_darks else target_items).append(_seq_container(
            "OSC_BIAS" + dark_tag,
            [_seq_container("50 bias", [_make_typed(
                "NINA.Sequencer.SequenceItem.Imaging.TakeExposure, "
                "NINA.Sequencer",
                ExposureTime=0.001, Gain=_pb_gain_offset(config)[0],
                Offset=_pb_gain_offset(config)[1],
                Binning=_make_typed(
                    "NINA.Core.Model.Equipment.BinningMode, NINA.Core",
                    X=1, Y=1),
                ImageType="BIAS", ExposureCount=0,
                ErrorBehavior=0, Attempts=1)],
                conditions=[_make_typed(
                    "NINA.Sequencer.Conditions.LoopCondition, "
                    "NINA.Sequencer",
                    CompletedIterations=0, Iterations=50)])],
            conditions=_bias_conds))
    if retry_darks:
        _items, _conds = retry_darks
        target_items.append(_wait_safe_until(
            dark_cap, 0, name=OSC_DARKS_WAIT_NAME,
            lead=[_seq_container("OSC_DARKS" + dark_tag,
                                 _items + [darks_done_hold(dark_cap, 0)],
                                 conditions=_conds)]))
    if has_safety and with_lights:
        # Shoot OSC lights while the roof is open, astro dusk to astro dawn
        # (PS-175). The loop waits for safe itself (bounded), so a roof that
        # never opens, or closes before dawn, falls through to the dawn-flat
        # window below instead of wedging in an unbounded WaitUntilSafe
        # (PS-36, 2026-09-26).
        target_items.append(_osc_wait_astro_dusk())
        segs = (osc_segments if osc_segments and (
            len(osc_segments) > 1 or osc_segments[0].get("hdr")) else None)
        target_items += _osc_roof_open_notice(
            config, segments_label(segs) if segs else None,
            light_lengths=light_lengths_of(segs) if segs else None)
        target_items.append(_osc_light_loop(config, segs))
        from photonscript.scheduler.nina_sequence_json import (
            _cooler_gate_spec, _cooler_gate_missing_notice)
        if _cooler_gate_spec(config, setpoint) is None:
            start_items += _cooler_gate_missing_notice(config)   # PS-61
        start_items += _osc_settle_gate_missing_notice(config)   # PS-27
        start_items += flat_cover.gate_missing_notice(config)    # PS-189

    # Dawn flats: the RC16's End area points both scopes at the flat spot
    # opposite the sun when imaging ends and holds until the OSC set's stop
    # (nina_sequence_json.dawn_flats_block); the OSC set runs in its own
    # planned window below.
    if cover:
        # PS-189: panel flats need no sky and no roof: at astro dawn (where
        # the light loop ends), cover closed, light on, then light off. This
        # replaces the PS-163 nautical-dawn sky flats.
        target_items.append(_wait_for_provider("DawnProvider", 0))
        target_items.append(flat_cover.panel_flats_block(config))
        return _companion_root(start_items, target_items, [
            *flat_cover.end_items(),
            _warm_camera(float(getattr(config, "gradual_warm_minutes", 0.0))),
            _pushover("Piggyback", "companion done: cover closed, panel off, "
                      "camera warm")])
    end_items = [_warm_camera(float(getattr(config, "gradual_warm_minutes", 0.0))),
                 _pushover("Piggyback", "companion calibration done: camera warm")]
    if not dawn_flats or flats_when(config) == "dusk":
        # 2026-10-21: no OSC dawn sky flats tonight (flats_when=dusk, or the
        # dusk flats already shot today's set)
        target_items.append(_annotation(
            "no OSC dawn sky flats tonight (flats_when "
            f"{flats_when(config)}; dusk flats cover them)"))
        return _companion_root(start_items, target_items, end_items)
    # 2026-10-24: the OSC dawn set at its planned window (flat_plan.py; the
    # sun-altitude model of the Piggy-600, not a fixed nautical dawn
    # offset), riding the RC16's flat-spot pointing. With the safety
    # monitor: a bounded wait for safe until the set's stop, then the set
    # under a SafetyMonitor condition (closed roof = junk flats). No
    # closing push: the window report counts the frames.
    plan = dawn_flat_plan(config, [], True)
    slots = (plan["rigs"].get("piggyback") or {}).get("slots") or []
    if not slots:
        target_items.append(_annotation(
            "no OSC dawn sky flat window fits this morning: " + "; ".join(
                f"{f}: {w}" for f, w in ((plan["rigs"].get("piggyback") or {})
                                          .get("skipped") or {}).items())))
        return _companion_root(start_items, target_items, end_items)
    from photonscript.scheduler.flat_plan import to_local
    from photonscript.scheduler.nina_sequence_json import (
        _time_condition_at, _wait_for_time_at)
    sl = slots[0]
    st, sp = to_local(config, sl["start"]), to_local(config, sl["stop"])
    target_items.append(_pushover(
        "Piggyback", f"dawn flats: {n} OSC sky flats {st:%H:%M}-{sp:%H:%M} "
        "(riding the RC16's flat-spot pointing)"))
    items = flat_slot_items(config, sl, n, osc=True, gain=_pb_gain_offset(config)[0],
                            offset=_pb_gain_offset(config)[1], safety=has_safety)
    if has_safety:
        items.insert(1, _seq_container(
            "WAIT_SAFE_FOR_OSC_FLATS", [_wait_for_timespan(WAIT_SAFE_STEP_S)],
            conditions=[_make_typed("NINA.Sequencer.Conditions.LoopWhileUnsafe, "
                                    "NINA.Sequencer"),
                        _time_condition_at(sp.hour, sp.minute)]))
    target_items.append(_seq_container(
        "DAWN_SKY_FLATS_OSC (" + ("skipped if unsafe: closed roof makes junk "
                                  "flats" if has_safety else
                                  "time-gated: no safety monitor") + ")",
        items, conditions=[_loop_once()]))
    return _companion_root(start_items, target_items, end_items)


def _companion_root(start_items: list, target_items: list, end_items: list) -> str:
    """The companion's root container (Start / Targets / End), linked."""
    import json as _json
    from photonscript.scheduler.nina_sequence_json import _seq_container
    root = _seq_container(
        "PhotonScript_PiggybackCompanion",
        [
            _seq_container("Start", start_items,
                           container_type="NINA.Sequencer.Container."
                           "StartAreaContainer, NINA.Sequencer"),
            _seq_container("Targets", target_items,
                           container_type="NINA.Sequencer.Container."
                           "TargetAreaContainer, NINA.Sequencer"),
            _seq_container("End", end_items,
                           container_type="NINA.Sequencer.Container."
                           "EndAreaContainer, NINA.Sequencer"),
        ],
        container_type="NINA.Sequencer.Container.SequenceRootContainer, "
                       "NINA.Sequencer")
    from photonscript.scheduler.nina_sequence_json import link_parents
    return _json.dumps(link_parents(root), indent=2)
