"""RC16 focus model (PS-76): a temperature-compensated focus lookup table and
measured filter offsets, learned from NINA's own autofocus reports.

Why this exists
---------------
focus_seeds.json holds six July records, and the post-night harvester that was
meant to grow it reads FOCPOS from sharp subs (HFR <= 4 px). Only 28 of 779
RC16 subs on record ever met that bar, and since PS-65 a narrowband sub's
FOCPOS is just "L autofocus + configured offset", so harvesting it would only
echo the configured offset back. The table has never grown past its July seed.

The clean signal is the autofocus run itself: every NINA AF writes a JSON
report with the filter, focuser temperature, best-focus position and the
curve fit quality. This module turns those reports into points and fits

    position = a[filter] + b * temperature

with ONE temperature slope b shared by every filter (the tube's thermal
expansion does not depend on the filter) and a per-filter intercept a[filter].
The filter offset is then a[filter] - a[ref] (ref = config.autofocus_filter),
measured at any temperature, and every AF (whatever its filter) helps pin the
slope. Robust: iterated MAD-sigma clipping drops a bad AF before it bends the
fit, and reports with a poor curve (R^2 below af_min_r2, too few points) never
enter at all.

What uses it
------------
- focus_seeds.seed_for(): when the model is at least "med" confidence for a
  filter, its prediction is the AF starting point (AF still always runs).
- runs.py backfill: ingest_af_reports() after each night (a no-op until
  config.nina_autofocus_reports_dir is set).
- GET /api/focus: summary() read-out (rc16.model).

Files (config.data_dir): focus_af_points.json (ingested AF points, append-only
with de-dup) and focus_model.json (the fitted model + lookup table, rebuilt on
every ingest). Nothing here talks to NINA or moves hardware.

Which rig (PS-76 follow-up)
---------------------------
Both NINA instances run as one Windows user, so both write AF reports into the
same %LOCALAPPDATA%/NINA/AutoFocus folder. Only RC16 reports may enter the RC16
model: classify_report() sorts each report by rig. With the matchers empty the
rule is: an RC16 report names an RC16 filter-wheel filter (nina_filter_names)
and lands inside the RC16 EAF range (focus_seeds clamp, 4000 to 7000);
anything else is the Piggy-600 (one-shot colour, no filter wheel, its own EAF
near piggyback_focus_seed) when its filter is empty or foreign, or its
position is nearer the Piggy-600 seed; otherwise it is left out. When NINA's
reports carry something better (camera, focuser or profile names, the file
name), focus_model_rc16_match / focus_model_piggyback_match take over, e.g.
"Filter=L|R|G|B|H|O|S;position:4000-7000" or "any~AP26MC". Piggy-600 reports
feed a separate read-only model (piggyback_focus_af_points.json /
piggyback_focus_model.json), shown in GET /api/focus; nothing seeds from it.

When ingest runs (PS-76 part 2)
-------------------------------
Until part 2 ingest ran only at the tail of the per-night backfill thread,
and that thread only starts when a night has UNGRADED frames. The live
grader grades every sub as it lands, so on a normal night the backfill never
ran and no AF report was ever read (2026-10-06: reports dir set, 0 points).
Now ingest_loop() (started with the service) ingests at startup and again
whenever the reports folder changes (polled every
focus_model_ingest_poll_s, so within a couple of minutes of each NINA AF),
plus a forced pass once a day; the backfill hook stays. POST
/api/focus/ingest and `photonscript focus-ingest` run it on demand. Each run
writes focus_ingest_status.json (what was read, parse failures, why reports
were rejected or left out) for GET /api/focus.

Model-driven focus (PS-76 part 2, focus_model_drive, default "seed")
--------------------------------------------------------------------
trust() says whether the RC16 model is good enough to replace the per-block
AF: enough L points, a fitted slope, and a fit scatter well inside the
critical focus zone (focus_cfz_steps, else the AF step size as a proxy).
focus_model_drive "seed" (the default, today's behavior): the model only
seeds each AF. "drive": the sequence moves the focuser to the focus table
position (focus_table.py) on filter and temperature changes (ExternalScript
-> POST /api/focus/model-move) for the filters whose table row passes the
per-filter trust checks, and keeps a periodic verify AF
(focus_model_verify_af_min).

Focuser counter shifts (focus table)
------------------------------------
The RC16 EAF dropped off USB twice in October 2026 and its step counter
reset; Jeremy re-zeroed it (focus_counter_epoch). Points before the epoch
are taken as they are. After it, an AF with a good curve (R^2 >=
SHIFT_MIN_R2) landing more than 3 sigma from the model is a counter shift:
counter_frame() re-anchors on that AF (every older point is translated by
the jump, nothing is averaged) until the next good AF says otherwise (back
in the old frame = a one-off bad AF, the shift is reverted). _rc16_points()
returns the points in the CURRENT frame, so every consumer (seeds, table,
moves, offsets) follows a shift with no extra code.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from photonscript.shared.fileops import replace_retry

logger = logging.getLogger(__name__)

POINTS_FILE = "focus_af_points.json"
MODEL_FILE = "focus_model.json"
PB_POINTS_FILE = "piggyback_focus_af_points.json"
PB_MODEL_FILE = "piggyback_focus_model.json"
INGEST_STATUS_FILE = "focus_ingest_status.json"
MOVES_FILE = "focus_model_moves.jsonl"
OSC_FILTER = "OSC"   # the Piggy-600's single channel (reports carry no filter)

# Fit guards
_MIN_TEMP_SPAN_C = 3.0     # within-filter temperature spread needed for a slope
_MIN_SIGMA_STEPS = 5.0     # floor on the robust sigma (EAF steps) for clipping
_CLIP_SIGMA = 3.0
_EXTRAP_MARGIN_C = 3.0     # predictions this far outside the fitted temps stay "high"

# Trust (model-driven focus): enough reference-filter AFs, and a fit scatter
# within this fraction of the critical focus zone. Without a CFZ (no config,
# no AF step data) the old fixed 25-step bar applies.
_TRUST_MIN_POINTS = 8
_TRUST_CFZ_FRACTION = 0.5
_TRUST_FALLBACK_SIGMA = 25.0
_MOVE_DEADBAND_STEPS = 8   # model-move: closer than this, leave the focuser

# Counter-shift detection (focus table): an AF this good landing more than
# SHIFT_SIGMA x the model scatter from the model is a focuser counter jump.
SHIFT_SIGMA = 3.0
SHIFT_MIN_R2 = 0.9
_SHIFT_MIN_BASE_POINTS = 8

DRIVE_SEED = "seed"
DRIVE_DRIVE = "drive"

# Camera names that settle which rig wrote a report when a report carries
# them (NINA's AF report JSON normally names no camera; a plugin or a newer
# NINA may). Checked in the report's top-level text fields only.
_RC16_NAME_HINTS = ("AP26MC",)
_PB_NAME_HINTS = ("AP26CC",)


# --------------------------------------------------------------------------
# Report -> point
# --------------------------------------------------------------------------

def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _duration_s(v) -> float | None:
    """NINA writes Duration as a .NET TimeSpan string ('00:03:12.4410000')."""
    if v is None:
        return None
    if (x := _num(v)) is not None:
        return x
    m = re.match(r"^(?:(\d+)\.)?(\d+):(\d+):(\d+(?:\.\d+)?)$", str(v).strip())
    if not m:
        return None
    d, h, mi, s = m.groups()
    return (int(d or 0) * 86400 + int(h) * 3600 + int(mi) * 60 + float(s))


def _pos(fp) -> float | None:
    return _num(fp.get("Position")) if isinstance(fp, dict) else None


def norm_filter(name, config=None) -> str:
    """NINA profile filter name ('H') -> our filter class ('Ha'). Unknown
    names pass through unchanged."""
    name = str(name or "").strip()
    if config is not None:
        try:
            rev = config.reverse_filter_map()
            if name in rev:
                return rev[name]
        except Exception as e:  # noqa: BLE001
            logger.debug("focus_model: filter map unavailable: %s", e)
    return name


def point_from_report(report: dict, config=None, min_r2: float = 0.7,
                      min_points: int = 5) -> tuple[dict | None, str]:
    """One NINA AF report -> (point, "ok") or (None, reason it was rejected).

    A point is {filter, position, temp, r2, hfr, points, initial, duration_s,
    time, source, file}. Rejected: no best-focus position, fewer than
    min_points measure points, a parsable R^2 below min_r2. A report with no
    temperature is kept (temp=None) for the AF-run stats, but fit() ignores
    it because the model needs a temperature."""
    from photonscript.scheduler.focus_reports import _best_r2
    if not isinstance(report, dict):
        return None, "not a report"
    pos = _pos(report.get("CalculatedFocusPoint"))
    if pos is None or pos <= 0:
        return None, "no calculated focus position"
    mp = report.get("MeasurePoints")
    npts = len(mp) if isinstance(mp, list) else None
    if npts is not None and npts < min_points:
        return None, f"only {npts} measure points"
    r2 = _best_r2(report)
    if r2 is not None and r2 < min_r2:
        return None, f"R^2 {r2:.2f} < {min_r2:.2f}"
    cfp = report.get("CalculatedFocusPoint") or {}
    step = None
    if isinstance(mp, list):
        xs = sorted({x for q in mp if (x := _pos(q)) is not None})
        gaps = [b - a for a, b in zip(xs, xs[1:]) if b > a]
        step = round(_median(gaps)) if gaps else None
    return ({
        "filter": norm_filter(report.get("Filter")
                              or report.get("AutoFocusFilter"), config),
        "position": round(pos),
        "temp": (round(t, 2) if (t := _num(report.get("Temperature")))
                 is not None else None),
        "r2": (round(r2, 4) if r2 is not None else None),
        "hfr": _num(cfp.get("Value")),
        "points": npts,
        "initial": (round(p) if (p := _pos(report.get("InitialFocusPoint")))
                    is not None else None),
        "duration_s": _duration_s(report.get("Duration")),
        "step": step,
        "time": str(report.get("Timestamp") or report.get("Time") or ""),
        "source": "nina_af_report",
        "file": report.get("_file"),
    }, "ok")


# --------------------------------------------------------------------------
# Which rig wrote the report
# --------------------------------------------------------------------------

def _report_field(report: dict, name: str):
    """Field for a matcher clause: 'filter', 'position', 'temp', 'file',
    'any' (the whole report as text), or any dotted report key
    (e.g. CalculatedFocusPoint.Position, AutoFocuserName)."""
    low = name.strip().lower()
    if low == "any":
        return json.dumps(report, default=str)
    if low == "filter":
        return report.get("Filter") or report.get("AutoFocusFilter") or ""
    if low == "position":
        return _pos(report.get("CalculatedFocusPoint"))
    if low in ("temp", "temperature"):
        return report.get("Temperature")
    if low == "file":
        return report.get("_file") or ""
    cur = report
    for part in name.strip().split("."):
        if not isinstance(cur, dict):
            return None
        hit = next((k for k in cur if str(k).lower() == part.lower()), None)
        if hit is None:
            return None
        cur = cur[hit]
    return cur


_CLAUSE = re.compile(r"^\s*([A-Za-z_][\w.]*)\s*([~=:])\s*(.*?)\s*$")


def match_report(report: dict, spec: str) -> bool:
    """True when every ';'-separated clause of spec holds:
      field~a|b     substring (case-insensitive), any alternative
      field=a|b     exact (case-insensitive), any alternative
      field:lo-hi   number in range (either end may be empty)
    An unparseable clause never matches (fail closed)."""
    clauses = [c for c in (spec or "").split(";") if c.strip()]
    if not clauses:
        return False
    for c in clauses:
        m = _CLAUSE.match(c)
        if not m:
            return False
        field, op, arg = m.groups()
        v = _report_field(report, field)
        if op == ":":
            x = _num(v)
            lo, _, hi = arg.partition("-")
            if x is None:
                return False
            if lo.strip() and x < float(lo):
                return False
            if hi.strip() and x > float(hi):
                return False
            continue
        text = "" if v is None else str(v).strip().lower()
        alts = [a.strip().lower() for a in arg.split("|")]
        if op == "=" and text not in alts:
            return False
        if op == "~" and not any(a and a in text for a in alts):
            return False
    return True


def _rc16_filter_names(config) -> set[str]:
    names = {"L", "R", "G", "B", "Ha", "OIII", "SII", "H", "O", "S"}
    if config is not None:
        try:
            fmap = config.filter_name_map()
            names |= set(fmap) | set(fmap.values())
        except Exception as e:  # noqa: BLE001
            logger.debug("focus_model: filter map unavailable: %s", e)
    return {n.strip().lower() for n in names if n and n.strip()}


def _piggy_ref(config) -> float | None:
    try:
        from photonscript.scheduler.piggyback_focus import current_seed
        v = current_seed(config)
    except Exception:  # noqa: BLE001
        v = getattr(config, "piggyback_focus_seed", 0)
    return float(v) if v and float(v) > 0 else None


def _name_hint(report: dict) -> str | None:
    """'rc16' / 'piggyback' when a top-level text field (camera, focuser,
    profile name, file name) names exactly one rig's camera, else None."""
    text = " ".join(str(v) for k, v in report.items()
                    if isinstance(v, str)).upper()
    rc = any(h in text for h in _RC16_NAME_HINTS)
    pb = any(h in text for h in _PB_NAME_HINTS)
    if rc != pb:
        return "rc16" if rc else "piggyback"
    return None


def classify_report(report: dict, config=None) -> str | None:
    """'rc16', 'piggyback' or None (unknown: left out of both models).

    Order: the configured matchers when set; else a camera name in the
    report (AP26MC / AP26CC); else the filter + EAF range rule."""
    rc = (getattr(config, "focus_model_rc16_match", "") or "").strip()
    pb = (getattr(config, "focus_model_piggyback_match", "") or "").strip()
    if rc or pb:
        if rc and match_report(report, rc):
            return "rc16"
        if pb and match_report(report, pb):
            return "piggyback"
        if rc and pb:
            return None
        return "piggyback" if rc else "rc16"
    if (hint := _name_hint(report)) is not None:
        return hint
    from photonscript.scheduler.focus_seeds import _FOCPOS_MAX, _FOCPOS_MIN
    filt = str(_report_field(report, "filter") or "").strip().lower()
    pos = _report_field(report, "position")
    rc_filter = bool(filt) and filt in _rc16_filter_names(config)
    rc_range = pos is not None and _FOCPOS_MIN <= pos <= _FOCPOS_MAX
    if rc_filter and rc_range:
        return "rc16"
    if not rc_filter:
        return "piggyback"
    ref = _piggy_ref(config)
    if pos is not None and ref is not None:
        mid = (_FOCPOS_MIN + _FOCPOS_MAX) / 2
        if abs(pos - ref) < abs(pos - mid):
            return "piggyback"
    return None


def _point_rig(p: dict, config=None) -> str | None:
    """Rig of a stored point (points stored before the rig filter carry no
    tag: classify them from their filter and position)."""
    if p.get("rig"):
        return p["rig"]
    return classify_report({"Filter": p.get("filter"),
                            "CalculatedFocusPoint": {"Position": p.get("position")},
                            "_file": p.get("file")}, config)


def _key(p: dict) -> tuple:
    return (p.get("time"), p.get("filter"), p.get("position"))


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------

def _points_path(config, rig: str = "rc16") -> Path:
    return Path(config.data_dir) / (PB_POINTS_FILE if rig == "piggyback"
                                    else POINTS_FILE)


def _model_path(config, rig: str = "rc16") -> Path:
    return Path(config.data_dir) / (PB_MODEL_FILE if rig == "piggyback"
                                    else MODEL_FILE)


def load_points(config, rig: str = "rc16") -> list[dict]:
    p = _points_path(config, rig)
    try:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("focus_model: could not read %s: %s", p, e)
    return []


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    replace_retry(tmp, path)


# --------------------------------------------------------------------------
# Ambient temperature at each AF (the frozen EAF thermometer)
# --------------------------------------------------------------------------
# The RC16 EAF thermometer freezes (21.29 C for hours, focus_frozen_temps),
# and an AF report only carries the focuser's temperature. ingest_loop
# samples the NINA weather (AARO station) Temperature into
# focus_ambient.jsonl every AMBIENT_SAMPLE_S (and right before an ingest of
# a new report); every AF point gets "ambient", the nearest sample within
# AMBIENT_MATCH_MIN of its time; fit_temps() then fits a frozen reading at
# ambient + the learned focuser-minus-ambient bias.

AMBIENT_FILE = "focus_ambient.jsonl"
AMBIENT_SAMPLE_S = 300.0
AMBIENT_MATCH_MIN = 15.0
AMBIENT_KEEP_LINES = 20000     # ~70 days at one sample per 5 min
_MIN_BIAS_POINTS = 3
_ambient_last = {"t": 0.0}


def _ambient_path(config) -> Path:
    return Path(config.data_dir) / AMBIENT_FILE


def record_ambient(config, temp, now: datetime | None = None) -> bool:
    """Append one ambient sample {time (scope PC local, as NINA's AF report
    Timestamp), temp}. False when the value is not a temperature."""
    t = _num(temp)
    if t is None or not -60.0 < t < 60.0:
        return False
    now = now or datetime.now()
    path = _ambient_path(config)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"time": now.isoformat(timespec="seconds"),
                                "temp": round(t, 2)}) + "\n")
        if path.stat().st_size > AMBIENT_KEEP_LINES * 60:
            lines = path.read_text(encoding="utf-8").splitlines()
            path.write_text("\n".join(lines[-AMBIENT_KEEP_LINES:]) + "\n",
                            encoding="utf-8")
    except OSError as e:
        logger.debug("focus_model: ambient sample not written: %s", e)
        return False
    return True


def load_ambient(config) -> list[tuple]:
    """[(local datetime, temp)] oldest first."""
    out = []
    try:
        lines = _ambient_path(config).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for ln in lines:
        try:
            r = json.loads(ln)
            t = datetime.fromisoformat(str(r.get("time"))[:19])
        except (ValueError, TypeError):
            continue
        v = _num(r.get("temp"))
        if v is not None:
            out.append((t, v))
    out.sort(key=lambda x: x[0])
    return out


def ambient_at(samples: list[tuple], when, max_min: float = AMBIENT_MATCH_MIN):
    """The sample nearest `when` within max_min minutes, else None."""
    if when is None or not samples:
        return None
    best = min(samples, key=lambda s: abs((s[0] - when).total_seconds()))
    return best[1] if abs((best[0] - when).total_seconds()) <= max_min * 60 else None


def attach_ambient(pts: list[dict], samples: list[tuple]) -> int:
    """Set "ambient" on every point that has none and a sample near its
    time. Returns how many were set."""
    n = 0
    for p in pts:
        if p.get("ambient") is not None:
            continue
        a = ambient_at(samples, _when(p))
        if a is not None:
            p["ambient"] = a
            n += 1
    return n


def _frozen_temps(config) -> list[float]:
    out = []
    for tok in str(getattr(config, "focus_frozen_temps", "") or "").split(","):
        if (v := _num(tok.strip())) is not None:
            out.append(v)
    return out


def fit_temps(pts: list[dict], config=None) -> list[dict]:
    """The points the fit should use: a point whose EAF temperature is a
    known frozen reading (focus_frozen_temps) or missing, with an ambient
    recorded at its AF, gets temp = ambient + the median focuser-minus-
    ambient bias of the points with both (0 under _MIN_BIAS_POINTS), the
    EAF value kept as temp_eaf and temp_source "ambient". Other points are
    returned unchanged. focus_model_ambient_fit off: the points as stored."""
    if config is not None and not getattr(config, "focus_model_ambient_fit", True):
        return list(pts or [])
    frozen = _frozen_temps(config) if config is not None else []

    def is_frozen(t):
        return t is None or any(abs(t - v) < 0.006 for v in frozen)
    diffs = [float(p["temp"]) - float(p["ambient"]) for p in pts or []
             if _num(p.get("temp")) is not None and _num(p.get("ambient")) is not None
             and not is_frozen(_num(p.get("temp")))]
    bias = _median(diffs) if len(diffs) >= _MIN_BIAS_POINTS else 0.0
    out = []
    for p in pts or []:
        t, a = _num(p.get("temp")), _num(p.get("ambient"))
        if a is not None and is_frozen(t):
            out.append(dict(p, temp=round(a + bias, 2), temp_eaf=t,
                            temp_source="ambient"))
        else:
            out.append(p)
    return out


async def sample_ambient(config, force: bool = False) -> float | None:
    """Read NINA #1's weather Temperature (GET /equipment/weather/info,
    read only) and record it, at most every AMBIENT_SAMPLE_S unless force.
    None when skipped or unreadable. Never raises."""
    now_m = time.monotonic()
    if not force and now_m - _ambient_last["t"] < AMBIENT_SAMPLE_S:
        return None
    base = str(getattr(config, "nina_base_url", "") or "").rstrip("/")
    if not base:
        return None
    _ambient_last["t"] = now_m
    try:
        from photonscript.scheduler.night_pause import nina_get
        wx = await nina_get(base, "/equipment/weather/info", timeout=5.0)
    except Exception as e:  # noqa: BLE001
        logger.debug("focus_model: no weather info: %s", e)
        return None
    if not isinstance(wx, dict) or wx.get("Connected") is False:
        return None
    t = _num(wx.get("Temperature"))
    if t is None or not record_ambient(config, t):
        return None
    return t


_INGEST_LOCK = threading.Lock()


def _status_path(config) -> Path:
    return Path(config.data_dir) / INGEST_STATUS_FILE


def load_ingest_status(config) -> dict | None:
    """The last ingest's result (focus_ingest_status.json), or None."""
    p = _status_path(config)
    try:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.debug("focus_model: could not read %s: %s", p, e)
    return None


def _save_status(config, out: dict, trigger: str) -> None:
    try:
        _write_json(_status_path(config),
                    dict(out, trigger=trigger,
                         at=datetime.now().isoformat(timespec="seconds")))
    except Exception as e:  # noqa: BLE001
        logger.debug("focus_model: could not write ingest status: %s", e)


def _reason_key(rig: str, why: str) -> str:
    """'R^2 0.41 < 0.70' -> 'rc16: R^2 below af_min_r2' style buckets."""
    if why.startswith("R^2"):
        why = "R^2 below af_min_r2"
    elif why.startswith("only"):
        why = "too few measure points"
    return f"{rig}: {why}"


def ingest_af_reports(config, reports_dir: str | None = None,
                      trigger: str = "backfill") -> dict:
    """Read every NINA AF report in the reports dir, sort each by rig, add
    the good ones not already stored, then refit and persist the models.
    Only RC16 reports reach the RC16 model; Piggy-600 reports go to their
    own store (focus_model_piggyback, default on). Never raises. One ingest
    at a time (the poller, the backfill and the API share a lock).

    Returns {enabled, dir, read, added, rejected, total, other_rig,
    unclassified, piggyback: {added, total}, files, parse_errors,
    reject_reasons, bad_files} and saves it as focus_ingest_status.json
    with the trigger (startup / poll / daily / backfill / api / cli)."""
    rdir = (reports_dir if reports_dir is not None else
            (getattr(config, "nina_autofocus_reports_dir", "") or "")).strip()
    if not rdir:
        return {"enabled": False, "read": 0, "added": 0, "rejected": 0,
                "total": len(load_points(config))}
    with _INGEST_LOCK:
        out = _ingest_locked(config, rdir)
    _save_status(config, out, trigger)
    return out


def _ingest_locked(config, rdir: str) -> dict:
    stats: dict = {}
    try:
        from photonscript.scheduler.focus_reports import load_reports
        reports = load_reports(rdir, stats=stats)
        min_r2 = float(getattr(config, "af_min_r2", 0.7))
        min_pts = int(getattr(config, "focus_model_min_af_points", 5))
        want_pb = bool(getattr(config, "focus_model_piggyback", True))
        stores = {"rc16": [], "piggyback": load_points(config, "piggyback")}
        moved = 0
        # points stored before the rig filter: re-sort them once
        for p in load_points(config, "rc16"):
            rig = _point_rig(p, config)
            if rig == "rc16":
                stores["rc16"].append(dict(p, rig="rc16"))
            elif rig == "piggyback":
                moved += 1
                stores["piggyback"].append(dict(p, rig="piggyback",
                                                filter=OSC_FILTER))
            else:
                moved += 1
        seen = {r: {_key(p) for p in pts} for r, pts in stores.items()}
        added = {"rc16": 0, "piggyback": 0}
        rejected = other = unknown = 0
        reasons: Counter = Counter()
        for rep in reports:
            rig = classify_report(rep, config)
            if rig is None:
                unknown += 1
                continue
            if rig != "rc16":
                other += 1
                if not want_pb:
                    continue
            pt, why = point_from_report(rep, config, min_r2, min_pts)
            if pt is None:
                if rig == "rc16":
                    rejected += 1
                reasons[_reason_key(rig, why)] += 1
                continue
            pt["rig"] = rig
            if rig == "piggyback":
                pt["filter"] = OSC_FILTER
            if _key(pt) in seen[rig]:
                continue
            seen[rig].add(_key(pt))
            stores[rig].append(pt)
            added[rig] += 1
        amb = load_ambient(config)
        for rig, pts in stores.items():
            pts.sort(key=lambda p: str(p.get("time") or ""))
            # the NINA weather ambient at each AF (focus_ambient.jsonl),
            # so the fit can bypass a frozen EAF thermometer
            n_amb = attach_ambient(pts, amb)
            if added[rig] or moved or n_amb:
                _write_json(_points_path(config, rig), pts)
            fpts = pts if rig == "piggyback" else window_points(
                counter_frame(fit_temps(pts, config), _counter_epoch(config),
                              _ref_filter(config))["points"], config)
            _write_json(_model_path(config, rig),
                        fit(fpts, ref_filter=(OSC_FILTER if rig == "piggyback"
                                              else _ref_filter(config))))
        logger.info("focus_model: %d AF report(s) read from %d file(s) "
                    "(%d unparseable), RC16 %d added / %d rejected / %d "
                    "stored, Piggy-600 %d added, %d other-rig, %d "
                    "unclassified", len(reports), stats.get("files", 0),
                    stats.get("parse_errors", 0), added["rc16"], rejected,
                    len(stores["rc16"]), added["piggyback"], other, unknown)
        return {"enabled": True, "dir": rdir,
                "dir_exists": stats.get("dir_exists", False),
                "files": stats.get("files", 0),
                "parse_errors": stats.get("parse_errors", 0),
                "bad_files": stats.get("bad_files", []),
                "read": len(reports), "added": added["rc16"],
                "rejected": rejected, "total": len(stores["rc16"]),
                "other_rig": other, "unclassified": unknown,
                "reject_reasons": dict(reasons),
                "piggyback": {"added": added["piggyback"],
                              "total": len(stores["piggyback"])}}
    except Exception as e:  # noqa: BLE001
        logger.warning("focus_model: ingest failed: %s", e)
        return {"enabled": True, "dir": rdir, "read": 0, "added": 0,
                "rejected": 0, "total": 0, "error": str(e),
                "dir_exists": stats.get("dir_exists", False),
                "files": stats.get("files", 0)}


def reports_signature(rdir: str) -> tuple | None:
    """(file count, newest mtime) of the reports folder: changes when NINA
    writes a new AF report. None when the folder cannot be read."""
    try:
        d = Path(rdir)
        if not d.is_dir():
            return None
        mt = [f.stat().st_mtime for f in d.glob("*.json")]
        return (len(mt), max(mt) if mt else 0.0)
    except OSError:
        return None


async def ingest_loop(get_config, sleep=None, ambient=None) -> None:
    """Background ingest (started with the service): once at startup, then
    whenever the reports folder changes (a new NINA AF report), checked
    every focus_model_ingest_poll_s, plus a forced pass every 24 h. A poll
    of 0 turns the loop off (the backfill hook and the API still ingest).
    The ingest itself runs in a worker thread. Never raises.

    sleep: test hook (an awaitable taking seconds); when it returns False
    the loop stops. ambient: test hook for sample_ambient(cfg, force)."""
    import asyncio
    sleep = sleep or asyncio.sleep
    ambient = ambient or sample_ambient
    last_sig = None
    last_full = 0.0
    first = True
    while True:
        poll = 120.0
        try:
            cfg = get_config()
            poll = float(getattr(cfg, "focus_model_ingest_poll_s", 120) or 0)
            rdir = (getattr(cfg, "nina_autofocus_reports_dir", "")
                    or "").strip()
            if poll > 0 and rdir:
                sig = await asyncio.to_thread(reports_signature, rdir)
                daily = time.time() - last_full >= 86400
                new_report = sig is not None and sig != last_sig and not first
                # the ambient at each AF: a sample every AMBIENT_SAMPLE_S
                # and one right before a new report is ingested
                await ambient(cfg, force=new_report)
                if first or daily or (sig is not None and sig != last_sig):
                    trig = "startup" if first else ("daily" if daily
                                                    else "poll")
                    res = await asyncio.to_thread(ingest_af_reports, cfg,
                                                  None, trig)
                    if res.get("added") or res.get("error"):
                        logger.info("focus_model: %s ingest: added %s, "
                                    "error %s", trig, res.get("added"),
                                    res.get("error"))
                    if res.get("added"):
                        # PS-144: configured offset vs same-night pairs
                        chk = await asyncio.to_thread(offset_check, cfg)
                        await offset_alert(cfg, chk)
                    if first or daily:
                        last_full = time.time()
                    first = False
                last_sig = sig
        except Exception as e:  # noqa: BLE001
            logger.warning("focus_model: ingest loop error: %s", e)
        if poll <= 0:
            poll = 600.0   # off: look again later in case it is turned on
        if await sleep(max(15.0, poll)) is False:
            return


def _ref_filter(config) -> str:
    return (getattr(config, "autofocus_filter", "") or "L").strip() or "L"


# --------------------------------------------------------------------------
# Fit
# --------------------------------------------------------------------------

def _median(xs):
    s = sorted(xs)
    n = len(s)
    if not n:
        return None
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _robust_sigma(res):
    if len(res) < 2:
        return None
    med = _median(res)
    return 1.4826 * _median([abs(r - med) for r in res])


def _pooled(pts):
    """Common-slope, per-filter-intercept least squares on (filter, T, P).
    Returns (slope or None, {filter: intercept}, within-filter Sxx)."""
    groups: dict[str, list[tuple[float, float]]] = {}
    for p in pts:
        groups.setdefault(p["filter"], []).append((p["temp"], p["position"]))
    sxx = sxy = 0.0
    means = {}
    for f, tp in groups.items():
        tb = sum(t for t, _ in tp) / len(tp)
        pb = sum(q for _, q in tp) / len(tp)
        means[f] = (tb, pb)
        sxx += sum((t - tb) ** 2 for t, _ in tp)
        sxy += sum((t - tb) * (q - pb) for t, q in tp)
    # need a real within-filter temperature spread to trust a slope
    spans = [max(t for t, _ in tp) - min(t for t, _ in tp)
             for tp in groups.values() if len(tp) >= 2]
    slope = (sxy / sxx) if (sxx > 0 and spans and max(spans) >= _MIN_TEMP_SPAN_C
                            and sum(len(v) for v in groups.values())
                            - len(groups) >= 2) else None
    b = slope or 0.0
    inter = {f: pb - b * tb for f, (tb, pb) in means.items()}
    return slope, inter, sxx


def fit(points: list[dict], ref_filter: str = "L") -> dict:
    """Fit position = a[filter] + b*temp with robust outlier rejection.

    Points without a temperature or filter are ignored. With too little
    temperature spread the slope is None and each filter's intercept is its
    mean position (a pure lookup, no temperature compensation)."""
    use = [p for p in points
           if p.get("filter") and _num(p.get("position")) is not None
           and _num(p.get("temp")) is not None]
    use = [dict(p, position=float(p["position"]), temp=float(p["temp"]))
           for p in use]
    rejected: list[dict] = []
    slope, inter, sxx = _pooled(use) if use else (None, {}, 0.0)
    sigma = None
    # Remove the single worst point per pass and refit (one at a time: a big
    # outlier drags its own filter's intercept, so a bulk cut would also throw
    # away that filter's good points). At most a third of the points go.
    max_drop = len(use) // 3
    while len(use) >= 4 and len(rejected) < max_drop:
        res = [p["position"] - (inter[p["filter"]] + (slope or 0.0) * p["temp"])
               for p in use]
        sigma = max(_robust_sigma(res) or 0.0, _MIN_SIGMA_STEPS)
        worst = max(range(len(use)), key=lambda i: abs(res[i]))
        if abs(res[worst]) <= _CLIP_SIGMA * sigma:
            break
        rejected.append(use.pop(worst))
        slope, inter, sxx = _pooled(use)

    b = slope or 0.0
    res_all = [p["position"] - (inter[p["filter"]] + b * p["temp"]) for p in use]
    sigma_all = _robust_sigma(res_all)
    slope_se = (sigma_all / math.sqrt(sxx)
                if (slope is not None and sigma_all and sxx > 0) else None)

    filters = {}
    for f in sorted(inter):
        fp = [p for p in use if p["filter"] == f]
        fres = [p["position"] - (inter[f] + b * p["temp"]) for p in fp]
        last = max(fp, key=lambda p: str(p.get("time") or ""))
        temps = [p["temp"] for p in fp]
        filters[f] = {
            "n": len(fp),
            "n_rejected": sum(1 for p in rejected if p["filter"] == f),
            "intercept": round(inter[f], 1),
            "scatter": (round(s, 1) if (s := _robust_sigma(fres)) is not None
                        else None),
            "t_min": round(min(temps), 2), "t_max": round(max(temps), 2),
            "median_temp": round(_median(temps), 2),
            "last_time": last.get("time"), "last_position": int(last["position"]),
            "last_temp": last["temp"],
        }

    offsets = {}
    if ref_filter in filters:
        ra = filters[ref_filter]
        for f, row in filters.items():
            if f == ref_filter:
                continue
            se = None
            if row["scatter"] is not None and ra["scatter"] is not None:
                se = math.sqrt(row["scatter"] ** 2 / row["n"]
                               + ra["scatter"] ** 2 / ra["n"])
            offsets[f] = {"steps": round(row["intercept"] - ra["intercept"]),
                          "se": (round(se, 1) if se is not None else None),
                          "n": row["n"], "n_ref": ra["n"]}

    all_temps = [p["temp"] for p in use]
    return {
        "version": 1,
        "ref_filter": ref_filter,
        "n_points": len(use),
        "n_rejected": len(rejected),
        "slope_steps_per_c": (round(slope, 2) if slope is not None else None),
        "slope_se": (round(slope_se, 2) if slope_se is not None else None),
        "sigma_steps": (round(sigma_all, 1) if sigma_all is not None else None),
        "temp_range": ([round(min(all_temps), 2), round(max(all_temps), 2)]
                       if all_temps else None),
        "filters": filters,
        "offsets": offsets,
        "lookup": lookup_table({"slope_steps_per_c": slope, "filters": filters}),
    }


# --------------------------------------------------------------------------
# Predict / lookup
# --------------------------------------------------------------------------

def predict(model: dict, filter_name: str, temp: float | None) -> dict | None:
    """Best-focus prediction for a filter at a temperature.

    Returns {position, confidence, basis} or None when the model has nothing
    for this filter. Confidence:
      high: >=5 AF points for the filter, a fitted slope, and temp inside the
            fitted range +/- 3 C
      med:  >=3 AF points and (a fitted slope, or temp inside the filter's
            own measured range), or temp unknown with >=3 points
      low:  anything else the model can still answer."""
    if not model:
        return None
    row = (model.get("filters") or {}).get(str(filter_name))
    if not row:
        return None
    slope = model.get("slope_steps_per_c")
    t = _num(temp)
    if t is None:
        pos = row["intercept"] + (slope or 0.0) * row["median_temp"]
        conf = "med" if row["n"] >= 3 else "low"
        return {"position": round(pos), "confidence": conf,
                "basis": "median temperature (no live temp)"}
    pos = row["intercept"] + (slope or 0.0) * t
    in_own = row["t_min"] - 1.0 <= t <= row["t_max"] + 1.0
    tr = model.get("temp_range") or [row["t_min"], row["t_max"]]
    near_fit = tr[0] - _EXTRAP_MARGIN_C <= t <= tr[1] + _EXTRAP_MARGIN_C
    if slope is not None and row["n"] >= 5 and near_fit:
        conf = "high"
    elif row["n"] >= 3 and ((slope is not None and near_fit) or in_own):
        conf = "med"
    else:
        conf = "low"
    return {"position": round(pos), "confidence": conf,
            "basis": ("temperature fit" if slope is not None
                      else "per-filter mean (no slope yet)")}


def lookup_table(model: dict, temps=None) -> dict:
    """{filter: {temp_c(str): position}} over whole-degree temps (the EAF
    reports FOCTEMP in 1 C steps). Only filters the model has."""
    temps = list(temps) if temps is not None else list(range(0, 36, 2))
    slope = model.get("slope_steps_per_c") or 0.0
    out = {}
    for f, row in (model.get("filters") or {}).items():
        out[f] = {str(t): round(row["intercept"] + slope * t) for t in temps}
    return out


def load_model(config) -> dict | None:
    p = _model_path(config)
    try:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("focus_model: could not read %s: %s", p, e)
    return None


def seed_position(config, filter_name: str, temp: float | None) -> int | None:
    """AF starting point from the model, or None to fall back to focus_seeds.
    Only 'med' or 'high' confidence predictions are used, and only when
    config.focus_model_seed is on."""
    if not bool(getattr(config, "focus_model_seed", True)):
        return None
    model = load_model(config)
    pr = predict(model or {}, filter_name, temp)
    if pr is None or pr["confidence"] not in ("med", "high"):
        return None
    return pr["position"]


def af_skip_readiness(model: dict, min_points: int = _TRUST_MIN_POINTS,
                      max_sigma: float = _TRUST_FALLBACK_SIGMA) -> dict:
    """Does the data support replacing AF with model moves? ready = enough
    reference-filter AF points, a fitted slope and a fit scatter at or below
    max_sigma. trust() picks max_sigma from the critical focus zone."""
    reasons = []
    if not model or not model.get("filters"):
        return {"ready": False, "reasons": ["no AF reports ingested yet"]}
    if model.get("slope_steps_per_c") is None:
        reasons.append(f"no temperature slope yet (needs a >= "
                       f"{_MIN_TEMP_SPAN_C:.0f} C spread within one filter)")
    ref = model.get("ref_filter", "L")
    fr = model["filters"].get(ref)
    if not fr or fr["n"] < min_points:
        reasons.append(f"{ref}: {fr['n'] if fr else 0} AF points, needs "
                       f"{min_points}")
    sig = model.get("sigma_steps")
    if sig is None or sig > max_sigma:
        reasons.append(f"fit scatter {sig} steps, needs <= {max_sigma:.0f}")
    return {"ready": not reasons, "reasons": reasons}


def _rc16_raw_points(config) -> list[dict]:
    """The stored RC16 points, frozen EAF temperatures replaced by the
    ambient at the AF (fit_temps)."""
    return fit_temps([p for p in load_points(config)
                      if _point_rig(p, config) == "rc16"], config)


def _rc16_points(config) -> list[dict]:
    """The stored RC16 AF points in the CURRENT focuser counter frame
    (counter_frame: identical to the stored points until a counter shift is
    detected after focus_counter_epoch), limited to the last
    focus_model_window_nights nights (window_points)."""
    return window_points(counter_frame(_rc16_raw_points(config),
                                       _counter_epoch(config),
                                       _ref_filter(config))["points"],
                         config)


def window_points(pts: list[dict], config) -> list[dict]:
    """The points of the last focus_model_window_nights nights (night =
    local time minus 12 h), counted back from the newest point's night;
    all of them when the setting is 0 or unset. Points with no time go."""
    try:
        n = int(getattr(config, "focus_model_window_nights", 0) or 0)
    except (TypeError, ValueError):
        n = 0
    if n <= 0:
        return pts
    nights = {}
    for p in pts or []:
        t = _when(p)
        if t is not None:
            nights[id(p)] = (t - timedelta(hours=12)).date()
    if not nights:
        return []
    first = max(nights.values()) - timedelta(days=n - 1)
    return [p for p in pts if id(p) in nights and nights[id(p)] >= first]


def drive_mode(config) -> str:
    """focus_model_drive as "seed" (default: the model seeds each AF, the
    sequence keeps its AFs) or "drive" (table moves for drive-ready
    filters). The old boolean values still work: true/on/1 = drive."""
    v = getattr(config, "focus_model_drive", DRIVE_SEED)
    if isinstance(v, bool):
        return DRIVE_DRIVE if v else DRIVE_SEED
    v = str(v or "").strip().lower()
    return DRIVE_DRIVE if v in (DRIVE_DRIVE, "true", "on", "1", "yes") \
        else DRIVE_SEED


def _counter_epoch(config) -> str:
    return str(getattr(config, "focus_counter_epoch", "") or "").strip()


_FRAME_CACHE: dict = {}


def counter_frame(pts: list[dict], epoch: str, ref_filter: str = "L",
                  sigma_mult: float = SHIFT_SIGMA,
                  min_r2: float = SHIFT_MIN_R2) -> dict:
    """Detect focuser counter shifts after `epoch` (a local
    'YYYY-MM-DDTHH:MM:SS'; empty = detection off) and return the points in
    the current counter frame.

    The model fitted on the points before the epoch predicts each later AF
    (in time order). A good AF (R^2 >= min_r2) more than sigma_mult x the
    fit scatter away opens a shift event: the frame re-anchors on it (the
    jump is the AF minus the prediction). The next good AF confirms it
    (it agrees with the new frame) or reverts it (it agrees with the old
    frame: the first AF was a one-off). Older points are translated into
    the newest frame, so a fit over them is anchored on the new AF instead
    of averaging it in.

    {points, events [{time, filter, position, predicted, delta, r2, status,
    prev_shift}], shift (steps, current frame minus the epoch frame),
    pending (the unconfirmed event or None), threshold}."""
    pts = list(pts or [])
    if not epoch:
        return {"points": pts, "events": [], "shift": 0, "pending": None,
                "threshold": None}
    pre = [p for p in pts if str(p.get("time") or "")[:19] < epoch]
    post = sorted((p for p in pts if str(p.get("time") or "")[:19] >= epoch),
                  key=lambda p: str(p.get("time") or ""))
    out = {"points": pts, "events": [], "shift": 0, "pending": None,
           "threshold": None}
    if not post or len(pre) < _SHIFT_MIN_BASE_POINTS:
        return out
    # the base fit is the expensive part: cache it on the pre-epoch points
    key = (epoch, ref_filter, tuple((p.get("time"), p.get("filter"),
                                     p.get("position"), p.get("temp"))
                                    for p in pre))
    hit = _FRAME_CACHE.get("base")
    if hit is not None and hit[0] == key:
        base = hit[1]
    else:
        base = fit(pre, ref_filter=ref_filter)
        _FRAME_CACHE["base"] = (key, base)
    if base.get("sigma_steps") is None:
        return out
    thr = sigma_mult * max(float(base["sigma_steps"]), _MIN_SIGMA_STEPS)
    slope = base.get("slope_steps_per_c") or 0.0
    rows = base.get("filters") or {}
    shift = 0.0
    pending = None
    shifts = []            # cumulative shift in force at each post point
    events = []
    for i, p in enumerate(post):
        pos, t = _num(p.get("position")), _num(p.get("temp"))
        row = rows.get(p.get("filter"))
        r2 = _num(p.get("r2"))
        good = r2 is not None and r2 >= min_r2
        if pos is None or t is None or row is None or not good:
            shifts.append(shift)
            continue
        pred = row["intercept"] + slope * t
        res = pos - (pred + shift)
        if pending is not None:
            old = pos - (pred + pending["prev_shift"])
            if abs(old) <= thr < abs(res):
                # back in the old frame: the event AF was a one-off
                shift = pending["prev_shift"]
                for j in range(pending["idx"], len(shifts)):
                    shifts[j] = shift
                pending["status"] = "reverted"
                pending = None
                res = old
            elif abs(res) <= thr:
                pending["status"] = "confirmed"
                pending = None
        if abs(res) > thr and pending is None:
            ev = {"time": p.get("time"), "filter": p.get("filter"),
                  "position": int(round(pos)),
                  "predicted": int(round(pred + shift)),
                  "delta": int(round(res)), "r2": r2,
                  "status": "provisional", "prev_shift": shift, "idx": i}
            shift += res
            events.append(ev)
            pending = ev
        shifts.append(shift)
    final = shift
    adj = {id(p): final - sh for p, sh in zip(post, shifts)}
    framed = []
    for p in pts:
        d = adj.get(id(p), final)    # pre-epoch points carry the full shift
        if round(d) and _num(p.get("position")) is not None:
            framed.append(dict(p, position=round(float(p["position"]) + d),
                               frame_shift=round(d)))
        else:
            framed.append(p)
    for ev in events:
        ev.pop("idx", None)
        ev["prev_shift"] = round(ev["prev_shift"])
    out = {"points": framed, "events": events, "shift": round(final),
           "pending": next((e for e in events
                            if e["status"] == "provisional"), None),
           "threshold": round(thr, 1)}
    return out


def counter_status(config) -> dict:
    """counter_frame() of the stored RC16 points, without the points:
    {epoch, events, shift, pending, threshold, flag}. flag is the
    "focuser counter shifted?" line while a shift waits for its next AF."""
    fr = counter_frame(_rc16_raw_points(config), _counter_epoch(config),
                       _ref_filter(config))
    pend = fr["pending"]
    return {"epoch": _counter_epoch(config) or None,
            "events": fr["events"], "shift": fr["shift"], "pending": pend,
            "threshold": fr["threshold"],
            "flag": (f"focuser counter shifted? {pend['filter']} AF "
                     f"{str(pend['time'])[:16]} landed {pend['delta']:+d} "
                     "steps from the table (R^2 "
                     f"{pend['r2']:.2f}); re-anchored on it until the next "
                     "AF confirms") if pend else None}


def cfz_steps(config, pts: list[dict] | None = None) -> tuple:
    """(critical focus zone in EAF steps, source). focus_cfz_steps when set;
    else the median AF step size of the stored AF runs (NINA's AF step is
    normally set near one CFZ, so it is a fair proxy); else (None, None)."""
    v = _num(getattr(config, "focus_cfz_steps", 0))
    if v and v > 0:
        return float(v), "config focus_cfz_steps"
    pts = _rc16_points(config) if pts is None else pts
    steps = [x for p in pts if (x := _num(p.get("step"))) and x > 0]
    if steps:
        return float(_median(steps)), "median AF step size"
    return None, None


def drive_filters(model: dict, min_n: int = 5) -> list[str]:
    """Filters with enough AF points of their own for a model move."""
    return sorted(f for f, row in ((model or {}).get("filters") or {}).items()
                  if row.get("n", 0) >= min_n)


_HO_MIN_TRAIN_NIGHTS = 5    # nights before a test night (heldout_error)
_HO_MAX_TEST_NIGHTS = 10
_HO_MIN_TEST_NIGHTS = 3
_HO_CACHE: dict = {}


def heldout_error(pts: list[dict], ref_filter: str = "L",
                  min_r2: float = SHIFT_MIN_R2) -> dict | None:
    """Out-of-sample error of the fit on the reference filter: each of the
    last _HO_MAX_TEST_NIGHTS nights (night = local time minus 12 h) that
    has >= _HO_MIN_TRAIN_NIGHTS earlier nights is predicted by fit() on the
    points of the earlier nights only. {sigma (robust, all residuals), n,
    nights, first_af_mean_abs, first_af_median, median} or None with fewer
    than _HO_MIN_TEST_NIGHTS test nights. AFs with R^2 under min_r2 are not
    scored (they still train)."""
    rows = []
    for p in pts or []:
        t = _when(p)
        if (t is None or not p.get("filter") or _num(p.get("position")) is None
                or _num(p.get("temp")) is None):
            continue
        rows.append(((t - timedelta(hours=12)).date(), t, p))
    if not rows:
        return None
    key = (ref_filter, len(rows), max(r[1] for r in rows).isoformat(),
           sum(float(r[2]["position"]) for r in rows))
    if key in _HO_CACHE:
        return _HO_CACHE[key]
    nights = sorted({r[0] for r in rows})
    tests = [n for i, n in enumerate(nights) if i >= _HO_MIN_TRAIN_NIGHTS]
    tests = tests[-_HO_MAX_TEST_NIGHTS:]
    res, first, used = [], [], 0
    for n in tests:
        train = [p for d, _, p in rows if d < n]
        score = sorted(((t, p) for d, t, p in rows
                        if d == n and p["filter"] == ref_filter
                        and (_num(p.get("r2")) is None
                             or _num(p.get("r2")) >= min_r2)),
                       key=lambda q: q[0])
        if not score:
            continue
        m = fit(train, ref_filter=ref_filter)
        row = (m.get("filters") or {}).get(ref_filter)
        if not row or row["n"] < _TRUST_MIN_POINTS:
            continue
        b = m.get("slope_steps_per_c") or 0.0
        rs = [float(p["position"]) - (row["intercept"] + b * float(p["temp"]))
              for _, p in score]
        res.extend(rs)
        first.append(rs[0])
        used += 1
    out = None
    if used >= _HO_MIN_TEST_NIGHTS and len(res) >= 2:
        out = {"sigma": round(_robust_sigma(res), 1), "n": len(res),
               "nights": used, "median": round(_median(res), 1),
               "first_af_mean_abs": round(sum(abs(x) for x in first)
                                          / len(first), 1),
               "first_af_median": round(_median(first), 1)}
    if len(_HO_CACHE) > 16:
        _HO_CACHE.clear()
    _HO_CACHE[key] = out
    return out


def trust(config, model: dict | None = None,
          pts: list[dict] | None = None) -> dict:
    """Is the RC16 model good enough to move the focuser instead of running
    AF (PS-76 part 2)? trusted = af_skip_readiness with the scatter bar at
    _TRUST_CFZ_FRACTION x CFZ (or 25 steps with no CFZ). mode = "drive" only
    when focus_model_drive is "drive" AND the model is trusted; otherwise
    "advisory" (the sequence keeps its AFs; the model seeds them)."""
    pts = _rc16_points(config) if pts is None else pts
    if model is None:
        model = fit(pts, ref_filter=_ref_filter(config))
    cfz, src = cfz_steps(config, pts)
    limit = (round(_TRUST_CFZ_FRACTION * cfz, 1) if cfz
             else _TRUST_FALLBACK_SIGMA)
    # 2026-11-28: judge the scatter on nights the fit has NOT seen (each
    # recent night predicted from the nights before it). The in-sample
    # sigma was circular while the counter-shift detector re-anchored
    # points until they agreed with the fit; held-out is what a drive move
    # tonight would actually miss by.
    ho = heldout_error(pts, _ref_filter(config))
    judged = dict(model, sigma_steps=ho["sigma"]) if ho else model
    rd = af_skip_readiness(judged, _TRUST_MIN_POINTS, limit)
    if ho:
        rd["reasons"] = [r.replace("fit scatter", f"held-out scatter "
                                   f"({ho['nights']} nights)")
                         for r in rd["reasons"]]
    on = drive_mode(config) == DRIVE_DRIVE
    return {"trusted": rd["ready"], "reasons": rd["reasons"],
            "cfz_steps": (round(cfz) if cfz else None), "cfz_source": src,
            "sigma_steps": model.get("sigma_steps"), "sigma_limit": limit,
            "heldout": ho,
            "sigma_basis": "held-out" if ho else "in-sample",
            "drive_enabled": on, "drive_mode": drive_mode(config),
            "mode": "drive" if (on and rd["ready"]) else "advisory",
            "filters": drive_filters(model),
            "verify_af_min": float(getattr(config, "focus_model_verify_af_min",
                                           120.0) or 0)}


def _night_of(ts: str):
    """Local night (evening date) of a NINA timestamp; None if unparseable.
    NINA writes local time with an offset; the first 19 chars suffice."""
    try:
        t = datetime.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return (t - timedelta(hours=12)).date()


def expected_temp(config, today=None, max_age_days: int = 21) -> dict | None:
    """A stand-in for tonight's focuser temperature when NINA cannot be asked
    (sequences are built before the focuser is connected): the temperature
    of the FIRST RC16 AF of the most recent night with AF reports, if that
    night is at most max_age_days old. {temp, night, basis} or None."""
    by_night: dict = {}
    for p in _rc16_points(config):
        t = _num(p.get("temp"))
        n = _night_of(p.get("time") or "")
        if t is None or n is None:
            continue
        by_night.setdefault(n, []).append((str(p.get("time")), t))
    if not by_night:
        return None
    night = max(by_night)
    today = today or datetime.now().date()
    if (today - night).days > max_age_days:
        return None
    first = min(by_night[night])
    return {"temp": round(first[1], 2), "night": night.isoformat(),
            "basis": f"first RC16 AF of the night of {night.isoformat()}"}


def model_move_target(config, filter_name: str, temp) -> dict:
    """Where a model-driven move (focus_model_drive "drive") should put the
    focuser for this filter at this temperature, or why it should not move.
    The position is the focus table row (focus_table.build_table: L
    intercept + slope x T + the measured filter offset); the filter must be
    drive-ready there and the row "high" confidence at this temperature.
    {move: bool, position?, reason, confidence?, offset_source?}.
    Read-only."""
    if drive_mode(config) != DRIVE_DRIVE:
        return {"move": False, "reason": "focus_model_drive is seed (the "
                "model seeds each AF; no table moves)"}
    t = _num(temp)
    if t is None:
        return {"move": False, "reason": "no focuser temperature"}
    from photonscript.scheduler.focus_table import build_table
    tab = build_table(config, temp=t)
    if tab.get("error"):
        return {"move": False, "reason": "focus table: " + tab["error"]}
    if not tab.get("trusted"):
        return {"move": False, "reason": "model not trusted: "
                + "; ".join(tab.get("trust_reasons") or [])}
    filt = norm_filter(filter_name, config)
    row = (tab.get("filters") or {}).get(filt)
    if not row or row.get("position") is None:
        return {"move": False, "reason": f"{filt}: no focus table row"}
    if not row.get("drive_ready"):
        return {"move": False, "reason": f"{filt} not drive-ready: "
                + "; ".join(row.get("drive_reasons") or [])}
    from photonscript.scheduler.focus_seeds import _clamp
    return {"move": True, "position": _clamp(row["position"]),
            "filter": filt, "temp": t, "confidence": row["confidence"],
            "offset": row["offset"], "offset_source": row["offset_source"],
            "reason": f"table {filt} at {t:.1f} C"}


def record_move(config, entry: dict) -> None:
    """Append one model-move outcome to focus_model_moves.jsonl."""
    try:
        path = Path(config.data_dir) / MOVES_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(dict(entry, at=datetime.now().isoformat(
                timespec="seconds"))) + "\n")
    except OSError as e:
        logger.debug("focus_model: could not log move: %s", e)


def recent_moves(config, n: int = 10) -> list[dict]:
    path = Path(config.data_dir) / MOVES_FILE
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def trigger_gate(config, temp, step_c, now: datetime | None = None,
                 moves: list[dict] | None = None,
                 last_af: datetime | None = None) -> dict:
    """The re-fire gate for a model move run by the block's temperature
    trigger (drive mode). NINA's AutofocusAfterTemperatureChangeTrigger
    measures from the LAST AF, and its runner here is a table move, not an
    AF, so once the temperature has crossed the step it fires before every
    sub until the next real AF. The gate moves the reference to the last
    table move: when a move (MOVED or IN_PLACE) newer than the newest AF
    was made within step_c of this temperature, hold (no move, no focuser
    travel). {hold, reason, ref_temp, ref_at}. moves / last_af: test
    hooks (default: focus_model_moves.jsonl and the newest stored AF)."""
    t, step = _num(temp), _num(step_c) or 1.0
    out = {"hold": False, "reason": "", "ref_temp": None, "ref_at": None}
    if t is None:
        return out
    moves = recent_moves(config, 200) if moves is None else moves
    ref = None
    for m in reversed(moves or []):
        if m.get("verdict") in ("MOVED", "IN_PLACE") and _num(m.get("temp")) is not None:
            ref = m
            break
    if ref is None:
        out["reason"] = "no table move yet: NINA's trigger stands"
        return out
    try:
        ref_at = datetime.fromisoformat(str(ref.get("at"))[:19])
    except (TypeError, ValueError):
        return out
    if last_af is None:
        times = [w for p in load_points(config) if (w := _when(p)) is not None]
        last_af = max(times) if times else None
    out.update(ref_temp=_num(ref["temp"]), ref_at=ref_at.isoformat(timespec="seconds"))
    if last_af is not None and last_af >= ref_at:
        out["reason"] = "an AF since the last table move: NINA's trigger stands"
        return out
    dt = abs(t - out["ref_temp"])
    if dt < step - 1e-9:
        out.update(hold=True, reason=(
            f"{t:.2f} C is {dt:.2f} C from the last table move "
            f"({out['ref_temp']:.2f} C at {out['ref_at']}), under the "
            f"{step:g} C step: the temperature trigger re-fired (it measures "
            "from the last AF)"))
    else:
        out["reason"] = f"{dt:.2f} C since the last table move: move"
    return out


def residuals(pts: list[dict], model: dict, n: int = 12) -> list[dict]:
    """The last n AF points with the model's prediction and the residual
    (measured minus model, EAF steps): how well the table would have done."""
    slope = model.get("slope_steps_per_c") or 0.0
    rows = (model.get("filters") or {})
    sig = model.get("sigma_steps")
    out = []
    usable = [p for p in pts if _num(p.get("temp")) is not None
              and _num(p.get("position")) is not None]
    for p in sorted(usable, key=lambda q: str(q.get("time") or ""))[-n:]:
        row = rows.get(p.get("filter"))
        pred = (round(row["intercept"] + slope * float(p["temp"]))
                if row else None)
        res = (int(round(float(p["position"]))) - pred
               if pred is not None else None)
        out.append({"time": p.get("time"), "filter": p.get("filter"),
                    "temp": p.get("temp"), "position": p.get("position"),
                    "initial": p.get("initial"), "predicted": pred,
                    "residual": res,
                    "outlier": bool(res is not None and sig
                                    and abs(res) > _CLIP_SIGMA
                                    * max(sig, _MIN_SIGMA_STEPS))})
    return out


def plot_points(pts: list[dict], n: int = 300) -> list[dict]:
    """The last n AF points, compact, for the dashboard scatter."""
    use = [p for p in pts if _num(p.get("temp")) is not None
           and _num(p.get("position")) is not None]
    use.sort(key=lambda q: str(q.get("time") or ""))
    return [{"f": p.get("filter"), "t": p.get("temp"), "p": p.get("position"),
             "time": p.get("time")} for p in use[-n:]]


def summary(config) -> dict:
    """Read-only view for GET /api/focus: the fitted model (refit from the
    stored points, nothing written), AF run stats, the last AF residuals,
    the last ingest, trust / drive state and phase-2 readiness."""
    pts = _rc16_points(config)
    model = fit(pts, ref_filter=_ref_filter(config))
    durs = [d for p in pts if (d := _num(p.get("duration_s"))) is not None]
    walks = [abs(p["position"] - p["initial"]) for p in pts
             if p.get("initial") is not None and p.get("position") is not None]
    tr = trust(config, model, pts)
    return {
        "enabled": bool((getattr(config, "nina_autofocus_reports_dir", "")
                         or "").strip()),
        "use_for_seeds": bool(getattr(config, "focus_model_seed", True)),
        "model": model,
        "af_runs": {
            "stored": len(pts),
            "median_duration_s": (round(_median(durs), 1) if durs else None),
            "median_seed_error_steps": (_median(walks) if walks else None),
        },
        "residuals": residuals(pts, model),
        "points": plot_points(pts),
        "expected_temp": expected_temp(config),
        "ingest": load_ingest_status(config),
        "trust": tr,
        "moves": recent_moves(config),
        "offset_check": offset_check(config, pts, model),
        "af_skip_readiness": {"ready": tr["trusted"],
                              "reasons": tr["reasons"]},
        "table": _table(config, pts),
    }


def _table(config, pts):
    """focus_table.build_table for the summary (the Focus card)."""
    from photonscript.scheduler.focus_table import build_table
    return build_table(config, pts=pts)


# --------------------------------------------------------------------------
# Configured vs measured filter offsets (PS-144)
# --------------------------------------------------------------------------
# The configured focus_filter_offsets ran at -187 for nine nights while the
# model put Ha at +123 (every NB sub about 2.8 CFZ inside focus). These read
# the offset straight from same-night reference/NB AF pairs (the dusk focus
# calibration produces exactly these) and flag a configured offset more than
# one CFZ away. Read-only; offset_alert() pushes once per measured night.

PAIR_MAX_GAP_MIN = 90.0    # an NB AF pairs with the nearest ref AF this close
OFFSET_ALERT_FILE = "focus_offset_alert.json"
# 2026-10-13: offset_check() measures with focus_table.pair_offsets (the
# table's pooled pairs: ref AF at most 30 min before, |dT| <= 1 C) over the
# AFs of the last OFFSET_ALERT_RECENT_DAYS, and alerts only on at least
# OFFSET_ALERT_MIN_PAIRS of them (one 2026-07-06 Ha pair at -106, paired
# across 90 min, alerted against the model's +121)
OFFSET_ALERT_MIN_PAIRS = 3
OFFSET_ALERT_RECENT_DAYS = 14.0


def _when(p: dict):
    try:
        return datetime.strptime(str(p.get("time") or "")[:19],
                                 "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def pair_offsets(pts: list[dict], ref_filter: str = "L",
                 slope: float | None = None,
                 max_gap_min: float = PAIR_MAX_GAP_MIN) -> dict:
    """Per filter, the offset from the reference filter measured on the most
    recent night with pairs: each AF in that filter pairs with the ref AFs
    of the same night just before and just after it (within max_gap_min;
    the mean of both when bracketed), delta = filter position - ref
    position, corrected by slope x (temperature difference) when both
    temperatures and a slope are known. {filter: {steps, n, night, spread,
    deltas}}; steps is the median delta."""
    by_night: dict = {}
    for p in pts or []:
        t = _when(p)
        pos = _num(p.get("position"))
        if t is None or pos is None or not p.get("filter"):
            continue
        by_night.setdefault((t - timedelta(hours=12)).date(), []).append(
            (t, p["filter"], pos, _num(p.get("temp"))))
    found: dict = {}
    for night in sorted(by_night):
        rows = by_night[night]
        refs = [r for r in rows if r[1] == ref_filter]
        if not refs:
            continue
        per: dict = {}
        for t, f, pos, temp in rows:
            if f == ref_filter:
                continue
            gap = max_gap_min * 60
            before = [r for r in refs if 0 <= (t - r[0]).total_seconds() <= gap]
            after = [r for r in refs if 0 < (r[0] - t).total_seconds() <= gap]
            near = ([max(before, key=lambda r: r[0])] if before else []) + \
                   ([min(after, key=lambda r: r[0])] if after else [])
            if not near:
                continue
            # bracketed (the calibration's L,X,L order): the mean of the ref
            # AF just before and just after; else the one ref AF in reach
            ds = []
            for r in near:
                d = pos - r[2]
                if slope and temp is not None and r[3] is not None:
                    d -= slope * (temp - r[3])
                ds.append(d)
            per.setdefault(f, []).append(sum(ds) / len(ds))
        for f, ds in per.items():
            found[f] = {"steps": round(_median(ds)), "n": len(ds),
                        "night": night.isoformat(),
                        "spread": round(max(ds) - min(ds)),
                        "deltas": [round(d) for d in ds]}
    return found


def _recent_points(pts: list[dict], days: float) -> list[dict]:
    """The AF points within `days` of the newest one (by local AF time)."""
    ts = [(t, p) for p in pts or [] if (t := _when(p)) is not None]
    if not ts:
        return []
    newest = max(t for t, _ in ts)
    return [p for t, p in ts if (newest - t).total_seconds() <= days * 86400]


def offset_check(config, pts: list[dict] | None = None,
                 model: dict | None = None) -> dict:
    """Configured focus_filter_offsets vs the pair measurement and the model
    offset, per filter. The measurement is focus_table.pair_offsets (pooled
    same-night pairs: the ref AF at most 30 min before, within 1 C) over the
    AFs of the last OFFSET_ALERT_RECENT_DAYS. A filter alerts when it has at
    least OFFSET_ALERT_MIN_PAIRS such pairs and |configured - measured| >
    one CFZ (cfz_steps: focus_cfz_steps, else the AF step size). Unlisted
    filters are configured 0 (the sequence applies no move). Never raises."""
    try:
        pts = _rc16_points(config) if pts is None else pts
        ref = _ref_filter(config)
        if model is None:
            model = fit(pts, ref_filter=ref)
        cfz, src = cfz_steps(config, pts)
        try:
            configured = config.focus_offset_map()
        except Exception:  # noqa: BLE001
            configured = {}
        from photonscript.scheduler import focus_table as ft
        pairs = ft.pair_offsets(_recent_points(pts, OFFSET_ALERT_RECENT_DAYS), ref,
                                model.get("slope_steps_per_c"))
        mo = model.get("offsets") or {}
        out = {}
        for f in sorted(set(configured) | set(pairs) | set(mo)):
            if f == ref:
                continue
            conf = int(configured.get(f, 0))
            meas = pairs.get(f)
            if meas:
                # "night" for the alert text and the once-per-night latch
                meas = dict(meas, night=meas.get("last_night"))
            diff = (conf - meas["steps"]) if meas else None
            enough = bool(meas and meas["n"] >= OFFSET_ALERT_MIN_PAIRS)
            out[f] = {"configured": conf, "listed": f in configured,
                      "measured": meas, "enough_pairs": enough,
                      "model": (mo.get(f) or {}).get("steps"),
                      "model_se": (mo.get(f) or {}).get("se"),
                      "diff": diff,
                      "alert": bool(cfz and enough and diff is not None
                                    and abs(diff) > cfz)}
        alerts = [f for f, r in out.items() if r["alert"]]
        return {"ref_filter": ref, "cfz_steps": (round(cfz) if cfz else None),
                "cfz_source": src, "min_pairs": OFFSET_ALERT_MIN_PAIRS,
                "recent_days": OFFSET_ALERT_RECENT_DAYS,
                "filters": out, "alerts": alerts,
                "alert": bool(alerts),
                "night": max((out[f]["measured"]["night"] for f in alerts),
                             default=None)}
    except Exception as e:  # noqa: BLE001
        logger.warning("focus_model: offset check failed: %s", e)
        return {"error": str(e), "filters": {}, "alerts": [], "alert": False}


def offset_alert_text(chk: dict) -> str:
    parts = []
    for f in chk.get("alerts") or []:
        r = chk["filters"][f]
        m = r["measured"]
        parts.append(f"{f}: configured {r['configured']:+d}, measured "
                     f"{m['steps']:+d} ({m['n']} pair(s), {m['night']})")
    return ("Focus offset from " + str(chk.get("ref_filter")) + " is off by "
            "more than one CFZ (" + str(chk.get("cfz_steps")) + " steps): "
            + "; ".join(parts) + ". Update PS_FOCUS_FILTER_OFFSETS on the "
            "System page.")


async def offset_alert(config, chk: dict | None = None, notify=None) -> bool:
    """One Pushover per measured night when offset_check() alerts (state in
    <data_dir>/focus_offset_alert.json). True when a push went out. Never
    raises."""
    try:
        chk = offset_check(config) if chk is None else chk
        if not chk.get("alert"):
            return False
        path = Path(config.data_dir) / OFFSET_ALERT_FILE
        try:
            last = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last = {}
        if last.get("night") == chk.get("night"):
            return False
        if notify is None:
            from photonscript.shared.pushover import notify
        msg = offset_alert_text(chk)
        await notify(config, msg, title="PhotonScript focus offsets", kind="info")
        _write_json(path, {"night": chk.get("night"), "alerts": chk["alerts"],
                           "at": datetime.utcnow().isoformat() + "Z",
                           "message": msg})
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("focus_model: offset alert failed: %s", e)
        return False


def piggyback_summary(config) -> dict:
    """Read-only Piggy-600 model from the AF reports sorted to it: one channel
    (OSC), its temperature slope once the data spans 3 C, the lookup table
    and the last AF residuals. Informational: nothing seeds from it yet."""
    pts = load_points(config, "piggyback")
    model = fit(pts, ref_filter=OSC_FILTER)
    durs = [d for p in pts if (d := _num(p.get("duration_s"))) is not None]
    return {
        "enabled": bool((getattr(config, "nina_autofocus_reports_dir", "")
                         or "").strip())
                   and bool(getattr(config, "focus_model_piggyback", True)),
        "model": model,
        "af_runs": {"stored": len(pts),
                    "median_duration_s": (round(_median(durs), 1) if durs
                                          else None)},
        "residuals": residuals(pts, model),
        "points": plot_points(pts),
    }
