"""PS-290: whole-night overview chart for the AARO morning report email.

First drawn by hand for the 2026-11-27 / 11-28 emails; Jeremy (2026-12-01)
wanted it back in every report. One PNG for the entire night, shared time
axis (UTC, MST underneath):
  top band     Safety (roof open / closed from the safety history, PS-303), the
               mount, which target each rig was on (RC16 row, Piggy-600 row) plus an
               activity row per rig from the NINA timeline (autofocus, slew and
               centre, flats, park) and annotated key events; one colour per
               target on both rigs, named in a Targets legend
  FWHM         RC16 and Piggy-600 sub-rows, with each rig's own QA gate; the
               upper limit follows the night (fwhm_range), so a soft night
               is drawn instead of pinned at the top
  eccentricity RC16 and Piggy-600 sub-rows, with each rig's own QA gate
  sky / stars  Piggy-600 sky background (e-/s/px, broadband) and RC16 stars detected
  kept hours   cumulative kept integration per rig over the night
Every sub is a marker: colour = QA class (kept / borderline / still rejected, the
classifier and colours of night_chart.py), shape = filter, hollow = test frame
(optics or tracking test, not counted), white bar = still rejected (second cue
for colour-blind readers, since green and red are close under deuteranopia).

usage: photonscript night-overview --date 2026-11-30 --out DIR [--notes notes.json]
   or: python -m photonscript.reporting.night_overview 2026-11-30 DIR --api <scope url>
           [--notes notes.json] [--run-json F] [--timeline-json F]
GET requests only (/api/runs/<date> and /api/runs/<date>/timeline).

notes (all keys optional), the night's own annotations, written by whoever
writes the report (the morning report task):
  {"cal_span": ["<utc start>", "<utc end>", "label"],   (a focus calibration block)
   "events": [["<utc>", "label"], ...],                 (extra rules + labels on top)
   "callouts": [{"row": "fwhm|ecc|sky|stars", "rig": "rc16|piggyback",
                  "at": "<utc>", "text": "..."}, ...]}
Re-arm, flats, park, dusk and dawn are found in the data; without callouts in
the notes, only the generic sky-jump callout is drawn.
"""
import argparse, json, math, os, re, urllib.request
from datetime import datetime, timedelta, timezone
from PIL import Image, ImageDraw, ImageFont

from photonscript.reporting import night_chart as _nc

S = 2                      # supersample: 1400 px design width, saved at 2800 px
W = 1400
L, R = 178, 26             # plot left / right edges (1x units)

# ink & chrome (dataviz reference palette, light mode)
SURF = (252, 252, 251)
INK, INK2, MUTED = (11, 11, 11), (82, 81, 78), (137, 135, 129)
GRID, AXIS = (225, 224, 217), (195, 194, 183)
NIGHT_OFF = (240, 239, 236)            # twilight shading
# QA classes: the exact colours of night_chart.py
QA = {"kept": (47, 138, 87), "borderline": (214, 150, 20), "rejected": (194, 65, 58)}
QA_LABEL = {"kept": "kept by QA", "borderline": "borderline", "rejected": "still rejected"}
# science-target identity, one colour per target on both rigs (PS-290: 8, so a
# 6-target night no longer gives Andromeda and M33 P2 the same blue); named in
# the Targets legend as well as inside each span
TARGET_COLS = [(42, 120, 214), (27, 175, 122), (232, 123, 164), (98, 80, 214),
               (0, 128, 128), (150, 96, 52), (185, 55, 90), (118, 128, 30)]
TARGET_TEXT = [(255, 255, 255), INK, INK, (255, 255, 255),
               (255, 255, 255), (255, 255, 255), (255, 255, 255), (255, 255, 255)]
TEST_FILL, TEST_TEXT = (214, 213, 205), INK2
UNNAMED = (236, 235, 230)
# activity rows (one per rig, under its target row)
ACT = {"exposing": (200, 221, 243), "autofocus": (98, 80, 214), "centering": (237, 161, 0),
       "slewing": (237, 161, 0), "flats": (176, 120, 176), "other": (150, 148, 142),
       "waiting": (225, 224, 217), "cooling": (225, 224, 217), "parked": INK}
ACT_LAYER = ["waiting", "cooling", "exposing", "other", "flats", "centering", "slewing",
             "autofocus", "parked"]          # draw order: quiet first, brief/important on top
# mount row (above the RC16 target row)
MOUNT = {"tracking": (104, 132, 120), "slewing": (237, 161, 0), "parked": INK,
         "offline": (82, 81, 78), "idle": (225, 224, 217)}
MOUNT_LABEL = {"tracking": "tracking (sidereal)", "parked": "parked", "offline": "parked, disconnected",
               "idle": "stopped"}
# PS-303: Safety row on top (the shared safety monitor: roof open = safe)
SAFETY = {"safe": (86, 160, 110), "unsafe": (194, 65, 58), "unknown": (225, 224, 217)}
SAFETY_LABEL = {"safe": "safe, roof open", "unsafe": "unsafe, roof closed",
                "unknown": "no safety record"}
AF_LINE = (214, 212, 230)               # light violet-grey rule at each autofocus
EVENT_LINE = (150, 148, 142)

FILTER_SHAPE = {"L": "circle", "R": "tri_down", "G": "pentagon", "B": "tri_right",
                "Ha": "square", "OIII": "diamond", "SII": "tri_up", "OSC": "hexagon"}
FILTER_ORDER = ["L", "R", "G", "B", "Ha", "OIII", "SII", "OSC"]


# ---------------------------------------------------------------- helpers
def P(v):
    return int(round(v * S))


_fonts = {}


def font(sz, bold=False):
    k = (sz, bold)
    if k not in _fonts:
        for f in (("segoeuib.ttf" if bold else "segoeui.ttf"), "arial.ttf"):
            try:
                _fonts[k] = ImageFont.truetype(f, P(sz)); break
            except OSError:
                pass
        else:
            _fonts[k] = ImageFont.load_default()
    return _fonts[k]


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def fwhm_range(values, base, gate):
    """PS-290: the FWHM sub-row's (lo, hi). base is the usual range; hi grows to
    the night's 95th percentile (+8%) so a soft night is drawn, not pinned at the
    top (2026-11-30: 27 Piggy subs over 10"), but never past 1.15 x the QA gate
    (everything above that is rejected anyway and stays pinned)."""
    lo, hi = base
    v = sorted(x for x in values if x is not None and x > 0)
    if not v:
        return lo, hi
    p95 = v[min(len(v) - 1, int(round(0.95 * (len(v) - 1))))]
    cap = max(hi, gate * 1.15) if gate else hi
    hi = min(max(hi, p95 * 1.08), cap)
    p05 = v[int(round(0.05 * (len(v) - 1)))]
    lo = min(lo, max(0.5, p05 * 0.9))
    return round(lo, 1), float(math.ceil(hi - 1e-9))


def target_colours(names):
    """{target: (fill, text colour)}, in first-seen order, cycling past 8."""
    return {n: (TARGET_COLS[i % len(TARGET_COLS)], TARGET_TEXT[i % len(TARGET_TEXT)])
            for i, n in enumerate(names)}


def kept_hours_series(subs, rig, t0, t1):
    """[(t, cumulative kept hours)] for one rig: a step at each kept science
    sub's end (kept = QA class kept or borderline, tests left out)."""
    pts, h = [(t0, 0.0)], 0.0
    for s in sorted((s for s in subs if s["rig"] == rig and not s.get("test")
                     and s.get("_cls") in ("kept", "borderline")),
                    key=lambda s: s.get("end_utc") or s["start_utc"]):
        t = ts(s.get("end_utc") or s["start_utc"])
        if not (t0 <= t <= t1):
            continue
        h += float(s.get("exp_s") or 0) / 3600.0
        pts.append((t, h))
    return pts


def get_json(url_or_file, is_file):
    if is_file:
        with open(url_or_file, encoding="utf-8") as f:
            return json.load(f)
    return json.load(urllib.request.urlopen(url_or_file, timeout=120))


def short_target(t):
    t = t or "?"
    m = re.match(r"Optics test (.+?) (L|Ha) [+-]?\d+$", t)
    if m:
        name = m.group(1).replace(" Nebula", "")
        return f"Optics test: {name}", True
    if t.startswith("Tracking test"):
        return "Dawn tracking test", True
    if t == "?":
        return "?", False
    return t.replace("M33 Core ", "M33 ").replace(" Nebula", ""), False


class Canvas:
    def __init__(self, h):
        self.h = h
        self.im = Image.new("RGB", (P(W), P(h)), SURF)
        self.d = ImageDraw.Draw(self.im)

    def text(self, x, y, s, sz=12, bold=False, fill=INK, anchor="la"):
        self.d.text((P(x), P(y)), s, font=font(sz, bold), fill=fill, anchor=anchor)

    def tlen(self, s, sz=12, bold=False):
        return self.d.textlength(s, font=font(sz, bold)) / S

    def rect(self, x0, y0, x1, y1, fill=None, outline=None, width=1):
        self.d.rectangle((P(x0), P(y0), P(x1), P(y1)), fill=fill, outline=outline,
                         width=P(width) if outline else 0)

    def rrect(self, x0, y0, x1, y1, r, fill):
        self.d.rounded_rectangle((P(x0), P(y0), P(x1), P(y1)), radius=P(r), fill=fill)

    def line(self, x0, y0, x1, y1, fill, width=1.0):
        self.d.line((P(x0), P(y0), P(x1), P(y1)), fill=fill, width=max(1, P(width)))

    def dashed_h(self, x0, x1, y, fill, dash=6, gap=4, width=1.2):
        x = x0
        while x < x1:
            self.line(x, y, min(x + dash, x1), y, fill, width)
            x += dash + gap

    def hatch(self, x0, y0, x1, y1, bg, ink, step=5):
        w, h = max(P(x1 - x0), 1), max(P(y1 - y0), 1)
        tile = Image.new("RGB", (w, h), bg)
        td = ImageDraw.Draw(tile)
        for k in range(-h, w, P(step)):
            td.line((k, h, k + h, 0), fill=ink, width=max(1, P(0.8)))
        self.im.paste(tile, (P(x0), P(y0)))

    def marker(self, cx, cy, shape, r, col, hollow=False, bar=False):
        pts = _shape_pts(shape, cx, cy, r)
        ring = _shape_pts(shape, cx, cy, r + 1.0)          # 1x 1px surface ring
        if shape in ("circle", "square"):
            self._prim(shape, cx, cy, r + 1.0, fill=SURF)
        else:
            self.d.polygon([(P(x), P(y)) for x, y in ring], fill=SURF)
        if hollow:
            self._prim(shape, cx, cy, r, fill=SURF, outline=col, width=1.5, pts=pts)
        else:
            self._prim(shape, cx, cy, r, fill=col, pts=pts)
        if bar:
            self.line(cx - r * 0.8, cy, cx + r * 0.8, cy, col if hollow else SURF, 1.4)

    def _prim(self, shape, cx, cy, r, fill=None, outline=None, width=1, pts=None):
        box = (P(cx - r), P(cy - r), P(cx + r), P(cy + r))
        w = P(width) if outline else 0
        if shape == "circle":
            self.d.ellipse(box, fill=fill, outline=outline, width=w)
        elif shape == "square":
            rr = r * 0.88
            self.d.rectangle((P(cx - rr), P(cy - rr), P(cx + rr), P(cy + rr)),
                             fill=fill, outline=outline, width=w)
        else:
            pts = pts or _shape_pts(shape, cx, cy, r)
            self.d.polygon([(P(x), P(y)) for x, y in pts], fill=fill, outline=outline, width=w)


def _shape_pts(shape, cx, cy, r):
    import math
    if shape == "diamond":
        k = r * 1.15
        return [(cx, cy - k), (cx + k, cy), (cx, cy + k), (cx - k, cy)]
    if shape == "tri_up":
        k = r * 1.2
        return [(cx, cy - k), (cx + k, cy + k * 0.8), (cx - k, cy + k * 0.8)]
    if shape == "tri_down":
        k = r * 1.2
        return [(cx, cy + k), (cx + k, cy - k * 0.8), (cx - k, cy - k * 0.8)]
    if shape == "tri_right":
        k = r * 1.2
        return [(cx + k, cy), (cx - k * 0.8, cy - k), (cx - k * 0.8, cy + k)]
    if shape in ("pentagon", "hexagon"):
        n = 5 if shape == "pentagon" else 6
        off = -math.pi / 2 if n == 5 else 0
        k = r * 1.08
        return [(cx + k * math.cos(off + 2 * math.pi * i / n), cy + k * math.sin(off + 2 * math.pi * i / n))
                for i in range(n)]
    k = r
    return [(cx - k, cy - k), (cx + k, cy - k), (cx + k, cy + k), (cx - k, cy + k)]


# ---------------------------------------------------------------- data shaping
def build_spans(subs, rig, merge_gap_min):
    """Contiguous target spans per rig from the subs (start/end of each frame)."""
    out = []
    for s in sorted((s for s in subs if s["rig"] == rig), key=lambda s: s["start_utc"]):
        name, test = short_target(s.get("target"))
        a, b = ts(s["start_utc"]), ts(s.get("end_utc") or s["start_utc"])
        filt = s.get("filter") or ""
        if out and out[-1]["name"] == name and (a - out[-1]["end"]).total_seconds() < merge_gap_min * 60:
            sp = out[-1]
            sp["end"] = max(sp["end"], b)
            sp["n"] += 1
            if sp["parts"][-1][0] == filt:
                sp["parts"][-1][2] = b
            else:
                sp["parts"].append([filt, a, b])
        else:
            out.append({"name": name, "test": test, "start": a, "end": b, "n": 1, "parts": [[filt, a, b]]})
    return out


def timeline_rows(tl):
    return {row["id"]: row["segments"] for row in tl.get("rows") or []}


def safety_segments(tl, t0, t1):
    """PS-303: (state, start, end) covering [t0, t1] for the Safety row.
    The timeline's "safety" row holds only the unsafe windows; with the
    safety history as source (safety_source, or the row's own source on a
    scope that predates PS-303) the rest of the timeline's span is safe.
    The Pushover fallback only knows the closed windows, so the rest stays
    unknown there, as on the dashboard Roof row."""
    row = next((r for r in tl.get("rows") or [] if r.get("id") == "safety"), None)
    src = tl.get("safety_source") or (row or {}).get("source")
    unsafe = sorted((max(ts(sg["start"]), t0), min(ts(sg["end"]), t1))
                    for sg in (row or {}).get("segments") or [])
    unsafe = [(a, b) for a, b in unsafe if b > a]
    lo, hi = t0, t1
    if src == "history":
        if tl.get("t0"):
            lo = max(t0, min(ts(tl["t0"]), t1))
        if tl.get("t1"):
            hi = min(t1, max(ts(tl["t1"]), lo))
    out, t = [], t0
    for a, b in unsafe:
        if a > t:
            out += _known_gap(t, a, lo, hi, src)
        out.append(("unsafe", max(a, t), b))
        t = max(t, b)
    if t1 > t:
        out += _known_gap(t, t1, lo, hi, src)
    merged = []
    for st, a, b in out:
        if b <= a:
            continue
        if merged and merged[-1][0] == st and merged[-1][2] >= a:
            merged[-1] = (st, merged[-1][1], max(b, merged[-1][2]))
        else:
            merged.append((st, a, b))
    return merged


def _known_gap(a, b, lo, hi, src):
    """A stretch with no unsafe window: safe inside the history's span."""
    if src != "history":
        return [("unknown", a, b)]
    return [("unknown", a, min(b, lo)), ("safe", max(a, lo), min(b, hi)),
            ("unknown", max(a, hi), b)]


def derive_activity(segs):
    """Autofocus, slew/centre, park and flats blocks from one rig's NINA segments."""
    blocks, af_ends, focus_cal, stuck = [], [], None, []
    for sg in segs:
        st = sg["state"]
        a, b = ts(sg["start"]), ts(sg["end"])
        if st in ACT and st != "flats":        # flats come from the cover open/close pairs below
            blocks.append((st, a, b))
        if st == "autofocus":
            af_ends.append(b)
            if (b - a).total_seconds() > 20 * 60:
                stuck.append((a, b))
    # focus calibration: >=3 autofocus runs separated only by filter/focuser moves
    run = []
    for sg in segs + [{"state": "end", "label": "", "start": "2100-01-01T00:00:00Z", "end": "2100-01-01T00:00:00Z"}]:
        if sg["state"] == "autofocus":
            run.append(sg)
        elif sg.get("label") in ("Switch Filter", "Move Focuser Relative", "Move Focuser") and run:
            continue
        else:
            if len(run) >= 3 and focus_cal is None:
                focus_cal = (ts(run[0]["start"]), ts(run[-1]["end"]), len(run))
            run = []
    # flats: exposures taken while the cover is closed (panel on), from the first
    # to the last of them (a close with no exposure, e.g. the 04:37 re-arm, is not
    # flats). PS-302: not cover close to cover open, which on 2026-12-05 drew the
    # Piggy panel closed at the 06:04 park until dawn as 6.5 h of flats.
    flats, closed, exp_start, exp_end = [], False, None, None
    for sg in segs:
        if sg["label"] == "Close Flat Panel Cover":
            closed, exp_start, exp_end = True, None, None
        elif closed and sg["state"] == "exposing":
            exp_start = exp_start or ts(sg["start"])
            exp_end = ts(sg["end"])
        elif closed and sg["label"] == "Open Flat Panel Cover":
            if exp_end:
                flats.append((exp_start, exp_end))
            closed = False
    if closed and exp_end:
        flats.append((exp_start, exp_end))
    for a, b in flats:
        blocks.append(("flats", a, b))
    # merge back-to-back long (stuck) autofocus runs
    merged = []
    for a, b in stuck:
        if merged and (a - merged[-1][1]).total_seconds() < 180:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return blocks, af_ends, focus_cal, merged, flats


KEPT_LINE = {"rc16": (11, 11, 11), "piggyback": (42, 120, 214)}
KEPT_NAME = {"rc16": "RC16", "piggyback": "Piggy-600"}


def _draw_kept(cv, series, X, yscale, lab, y0, y1, rng, t0, t1, W, R):
    """PS-290: cumulative kept hours, one step line per rig, value at the end."""
    cv.text(L - 168, (y0 + y1) / 2 - 8, lab, 13, True, INK, anchor="lm")
    cv.text(L - 168, (y0 + y1) / 2 + 9, "kept + borderline", 11, False, MUTED, anchor="lm")
    cv.line(L, y1, W - R, y1, AXIS, 0.8)
    hi = rng[1]
    step = 1 if hi <= 6 else 2 if hi <= 12 else 5
    v = step
    while v < hi:
        yv, _ = yscale(v, y0, y1, rng)
        cv.line(L, yv, W - R, yv, GRID, 0.6)
        cv.text(L - 6, yv, f"{v:g} h", 11, False, MUTED, anchor="rm")
        v += step
    ends = []
    for rig in ("rc16", "piggyback"):
        pts = series.get(rig) or []
        if len(pts) < 2:
            continue
        col = KEPT_LINE[rig]
        prev_x, prev_y = X(pts[0][0]), yscale(pts[0][1], y0, y1, rng)[0]
        for t, h in pts[1:]:
            x, yv = X(t), yscale(h, y0, y1, rng)[0]
            cv.line(prev_x, prev_y, x, prev_y, col, 1.8)      # flat until the sub ends
            cv.line(x, prev_y, x, yv, col, 1.8)               # then the step
            prev_x, prev_y = x, yv
        ends.append((prev_x, prev_y, f"{KEPT_NAME[rig]} {pts[-1][1]:.1f} h", col))
    ends.sort(key=lambda e: e[1])
    last_y = None
    for x, yv, txt, col in ends:                              # keep the two labels apart
        if last_y is not None and yv - last_y < 14:
            yv = last_y + 14
        last_y = yv
        cv.text(min(x + 6, W - R - cv.tlen(txt, 11, True) - 2), yv, txt, 11, True, col, anchor="lm")


# ---------------------------------------------------------------- main chart
def render(run, tl, date, out_path, notes=None):
    """Draw the night of `date` from /api/runs/<date> (run) and
    /api/runs/<date>/timeline (tl) into out_path; returns the per-rig counts."""
    nc = _nc
    notes = notes or {}
    subs = [s for s in run.get("subs") or [] if s.get("start_utc")]
    t0 = datetime.fromisoformat(f"{date}T00:00:00+00:00") + timedelta(days=1, hours=1)
    t1 = t0 + timedelta(hours=12)
    plan = run.get("plan") or {}
    dusk = ts(plan["dusk_utc"]) if plan.get("dusk_utc") else None
    dawn = ts(plan["dawn_utc"]) if plan.get("dawn_utc") else None

    def X(t):
        return L + (t - t0).total_seconds() / (t1 - t0).total_seconds() * (W - L - R)

    # QA class per sub (night_chart.py logic, each rig's own gates)
    gates = {}
    for s in subs:
        ge, gf = nc.gate(s, "ecc", 0.65), nc.gate(s, "fwhm", 5.5)
        gates.setdefault(s["rig"], (ge, gf))
        s["_cls"] = nc.classify(s, ge, gf)
    counts = {}
    for rig in ("rc16", "piggyback"):
        sci = [s for s in subs if s["rig"] == rig and not s.get("test")]
        counts[rig] = {k: sum(s["_cls"] == k for s in sci) for k in QA}
        counts[rig]["n"] = len(sci)
        counts[rig]["tests"] = sum(1 for s in subs if s["rig"] == rig and s.get("test"))

    rows = timeline_rows(tl)
    rc_blocks, rc_af, rc_cal, rc_stuck, _ = derive_activity(rows.get("rc16") or [])
    pg_blocks, pg_af, _, _, pg_flats = derive_activity(rows.get("piggyback") or [])
    park = [ts(sg["start"]) for sg in rows.get("rc16") or [] if sg["label"] == "Park Scope"]
    # a focus calibration the timeline cannot tell apart comes from the notes
    if notes.get("cal_span"):
        a_, b_, lab_ = notes["cal_span"]
        rc_cal = (ts(a_), ts(b_), lab_)
    elif rc_cal:
        rc_cal = (rc_cal[0], rc_cal[1], f"focus cal ({rc_cal[2]} AF)")

    # ---- events (data-derived where the data has them)
    events = []
    if plan.get("saved_at") and t0 < ts(plan["saved_at"]) < t1:
        events.append((ts(plan["saved_at"]).replace(second=0, microsecond=0), "re-arm"))
    for a, b in pg_flats:
        if dawn and a < dawn - timedelta(minutes=30):
            soul = any("Soul" in (s.get("target") or "") and s["rig"] == "piggyback"
                       and abs((ts(s["start_utc"]) - a).total_seconds()) < 1800 for s in subs)
            events.append((a, "quick Soul flats" if soul else "flats"))
    for p in park:
        events.append((p, "park"))
    if dusk:
        events.append((dusk, "dusk"))
    if dawn:
        events.append((dawn, "dawn"))
    # from the night log / report, not in the run or timeline API
    for t, lab in notes.get("events", []):
        events.append((ts(t), lab))
    events.sort()

    # ---------------------------------------------------------- layout (1x units)
    y = 14
    TITLE_Y = y
    LEG_Y = 74
    ANN_Y = 198                      # event label lane (up to 3 levels); a Targets legend row above it
    BAND_TOP = 256
    ROW_H, ROW_GAP, GROUP_GAP = 20, 3, 12
    band_rows = []
    yy = BAND_TOP
    for key in ("safety", "mount", "rc16_t", "rc16_a", "pg_t", "pg_a"):
        h = {"safety": 18, "mount": 18, "rc16_a": 16, "pg_a": 16}.get(key, ROW_H)
        band_rows.append((key, yy, yy + h))
        yy += h + (GROUP_GAP if key in ("rc16_a", "mount") else
                   5 if key == "safety" else ROW_GAP)
    BAND_BOT = yy - ROW_GAP
    def _fw(rig, base):
        vals = [s.get("fwhm_arcsec") for s in subs if s["rig"] == rig and not s.get("test")]
        return fwhm_range(vals, base, gates.get(rig, (None, None))[1])
    kept_series = {rig: kept_hours_series(subs, rig, t0, t1) for rig in ("rc16", "piggyback")}
    kept_max = max([pts[-1][1] for pts in kept_series.values()] + [1.0])
    panels = [
        ("fwhm", "FWHM, star size in arcsec (lower is sharper)",
         [("rc16", "RC16", 120, _fw("rc16", (2.5, 10.0))),
          ("piggyback", "Piggy-600", 84, _fw("piggyback", (5.5, 10.0)))]),
        ("ecc", "Eccentricity (0 round, 1 a line)",
         [("rc16", "RC16", 108, (0.2, 0.95)), ("piggyback", "Piggy-600", 84, (0.15, 0.85))]),
        ("sky", "Sky and transparency",
         [("piggyback", "Piggy-600 sky", 84, (0.3, 10.0)), ("rc16", "RC16 stars", 84, (20, 450))]),
        ("kept", "Kept integration, hours so far",
         [("both", "Both rigs", 84, (0.0, math.ceil(kept_max * 1.1 * 2) / 2))]),
    ]
    PANEL_HEAD = 34
    PANEL_GAP = 16
    SUB_GAP = 8
    yy = BAND_BOT + 26
    layout = []
    for key, title, subrows in panels:
        head = yy
        yy += PANEL_HEAD
        rl = []
        for rig, lab, h, rng in subrows:
            rl.append((rig, lab, yy, yy + h, rng))
            yy += h + SUB_GAP
        yy += PANEL_GAP - SUB_GAP
        layout.append((key, title, head, rl))
    PLOT_BOT = yy - PANEL_GAP
    H = PLOT_BOT + 62
    cv = Canvas(H)

    # ---------------------------------------------------------- twilight shading
    def shade(a, b, y0, y1):
        if a < b:
            cv.rect(X(a), y0, X(b), y1, fill=NIGHT_OFF)
    for y0, y1 in [(BAND_TOP - 4, BAND_BOT + 4)] + [(r[2], r[3]) for p in layout for r in p[3]]:
        if dusk:
            shade(t0, min(dusk, t1), y0, y1)
        if dawn:
            shade(max(dawn, t0), t1, y0, y1)

    # ---------------------------------------------------------- title + legend
    rc, pg = counts["rc16"], counts["piggyback"]
    cv.text(L - 150, TITLE_Y, f"AARO whole night {date}   (UTC {t0:%Y-%m-%d %H:%M} to {t1:%H:%M}, MST = UTC-7)",
            22, True)
    sub = (f"RC16  {rc['kept']} kept of {rc['n']} science subs  ({rc['borderline']} borderline, "
           f"{rc['rejected']} still rejected)        Piggy-600  {pg['kept']} kept of {pg['n']}  "
           f"({pg['borderline']} borderline, {pg['rejected']} still rejected)        "
           f"test frames hollow, not counted ({rc['tests']} RC16, {pg['tests']} Piggy)")
    cv.text(L - 150, TITLE_Y + 34, sub, 14, False, INK2)

    lx = L - 150
    cv.text(lx, LEG_Y, "QA", 13, True, INK)
    lx += 28
    for k in QA:
        cv.marker(lx + 5, LEG_Y + 9, "circle", 5, QA[k], bar=(k == "rejected"))
        lab = QA_LABEL[k] + (" (white bar)" if k == "rejected" else "")
        cv.text(lx + 15, LEG_Y + 1, lab, 13, False, INK2)
        lx += 15 + cv.tlen(lab, 13) + 18
    cv.marker(lx + 5, LEG_Y + 9, "circle", 5, INK2, hollow=True)
    cv.text(lx + 15, LEG_Y + 1, "test frame", 13, False, INK2)
    lx += 15 + cv.tlen("test frame", 13) + 34
    cv.text(lx, LEG_Y, "Filter", 13, True, INK)
    lx += 44
    used = [f for f in FILTER_ORDER if any(s.get("filter") == f for s in subs)]
    for f in used:
        cv.marker(lx + 5, LEG_Y + 9, FILTER_SHAPE[f], 5, INK2)
        cv.text(lx + 15, LEG_Y + 1, f, 13, False, INK2)
        lx += 15 + cv.tlen(f, 13) + 16
    unused = [f for f in FILTER_ORDER if f not in used]
    if unused:
        cv.text(lx, LEG_Y + 1, "(" + " ".join(unused) + " not used tonight)", 12, False, MUTED)

    ly = LEG_Y + 24
    lx = L - 150
    cv.text(lx, ly, "Mount", 13, True, INK)
    lx += 64
    for lab, col in (("tracking at sidereal rate", MOUNT["tracking"]), ("slewing (moving)", MOUNT["slewing"]),
                     ("parked", MOUNT["parked"]), ("parked, disconnected", MOUNT["offline"]),
                     ("stopped", MOUNT["idle"])):
        cv.rect(lx, ly + 4, lx + 16, ly + 13, fill=col)
        cv.text(lx + 21, ly + 1, lab, 13, False, INK2)
        lx += 21 + cv.tlen(lab, 13) + 18
    ly += 24
    lx = L - 150
    cv.text(lx, ly, "Activity", 13, True, INK)
    lx += 64
    for lab, col in (("exposing", ACT["exposing"]), ("autofocus", ACT["autofocus"]),
                     ("slew + centre", ACT["slewing"]), ("flats", ACT["flats"]),
                     ("filter, focuser, scripts", ACT["other"]), ("waiting, cooling", ACT["waiting"])):
        cv.rect(lx, ly + 4, lx + 16, ly + 13, fill=col)
        cv.text(lx + 21, ly + 1, lab, 13, False, INK2)
        lx += 21 + cv.tlen(lab, 13) + 18
    ly += 24
    lx = L - 150
    cv.rect(lx, ly + 3, lx + 22, ly + 14, fill=TEST_FILL)
    cv.text(lx + 27, ly + 1, "test / calibration", 13, False, INK2)
    lx += 27 + cv.tlen("test / calibration", 13) + 18
    cv.hatch(lx, ly + 3, lx + 22, ly + 14, UNNAMED, AXIS)
    cv.text(lx + 27, ly + 1, "Piggy sub not matched to a target ('?')", 13, False, INK2)
    lx += 27 + cv.tlen("Piggy sub not matched to a target ('?')", 13) + 18
    cv.rect(lx, ly + 3, lx + 22, ly + 14, fill=NIGHT_OFF)
    cv.text(lx + 27, ly + 1, "twilight", 13, False, INK2)
    lx += 27 + cv.tlen("twilight", 13) + 18
    cv.line(lx, ly + 2, lx, ly + 15, AF_LINE, 2)
    cv.text(lx + 6, ly + 1, "autofocus run (metric rows)", 13, False, INK2)

    # PS-290: the target colours, named (a span too short for its label is still identified)
    sci_names = []
    for s in sorted(subs, key=lambda s: s["start_utc"]):
        n, test = short_target(s.get("target"))
        if not test and n != "?" and n not in sci_names:
            sci_names.append(n)
    col_of = target_colours(sci_names)
    ly += 24
    lx = L - 150
    cv.text(lx, ly, "Targets", 13, True, INK)
    lx += 64
    for n in sci_names:
        if lx + 21 + cv.tlen(n, 13) > W - R:
            break
        cv.rect(lx, ly + 3, lx + 16, ly + 14, fill=col_of[n][0])
        cv.text(lx + 21, ly + 1, n, 13, False, INK2)
        lx += 21 + cv.tlen(n, 13) + 18

    # ---------------------------------------------------------- band
    band = {k: (a, b) for k, a, b in band_rows}
    labels = {"safety": "Safety", "mount": "Mount", "rc16_t": "RC16 target", "rc16_a": "RC16 activity",
              "pg_t": "Piggy-600 target", "pg_a": "Piggy activity"}
    for k, (a, b) in band.items():
        is_t = k.endswith("_t") or k in ("mount", "safety")
        cv.text(L - 10, (a + b) / 2, labels[k], 13 if is_t else 11, is_t, INK if is_t else MUTED, anchor="rm")
        cv.line(L, b + 1, W - R, b + 1, GRID, 0.6)

    def candidates(name):
        if name == "?":
            return ["not named"]
        if name.startswith("Optics test: "):
            n = name[len("Optics test: "):]
            return [name, f"{n} test", n]
        if name.startswith("focus cal"):
            return [name, name.replace("focus ", ""), "focus cal"]
        if name == "Dawn tracking test":
            return [name, "Dawn test"]
        out = [name]
        if name.startswith("M33 "):
            out.append(name[4:])
        return out

    occupied = {"rc16_t": [], "pg_t": []}     # drawn x-intervals per row
    pending = []                              # (key, xa, xb, [candidate texts], text colour)

    def draw_span(key, a, b, name, test, parts=None):
        y0, y1 = band[key]
        xa, xb = max(X(a), L), min(X(b), W - R)
        if xb - xa < 2:
            xb = xa + 2
        occupied[key].append((xa, xb))
        if name == "?":
            cv.hatch(xa, y0, xb, y1, UNNAMED, AXIS)
            tcol = MUTED
        else:
            _, tcol = (TEST_FILL, TEST_TEXT) if test else col_of.get(name, (TEST_FILL, INK))
            fill = TEST_FILL if test else col_of.get(name, (TEST_FILL, INK))[0]
            cv.rect(xa, y0, xb - 1, y1, fill=fill)
        if parts and len(parts) > 1 and not test:
            for i, (f, pa, pb) in enumerate(parts):
                pxa = xa if i == 0 else max(X(pa), xa)
                pxb = xb if i == len(parts) - 1 else min(X(parts[i + 1][1]), xb)
                if i > 0:
                    cv.line(pxa - 1, y0, pxa - 1, y1, SURF, 2)
                cands = [f"{c} {f}" for c in candidates(name)] if i == 0 else [f]
                pending.append((key, pxa, pxb, cands, tcol, False))
        else:
            pending.append((key, xa, xb, candidates(name), tcol, name != "?"))

    for key, rig, gap in (("rc16_t", "rc16", 12), ("pg_t", "piggyback", 8)):
        for sp in build_spans(subs, rig, gap):
            draw_span(key, sp["start"], sp["end"], sp["name"], sp["test"], sp["parts"])
    if rc_cal:
        draw_span("rc16_t", rc_cal[0], rc_cal[1], rc_cal[2], True)

    # labels: inside the span if a candidate fits, else just right of it if that
    # stretch of the row is empty, else no label (the span keeps its colour)
    for key, xa, xb, cands, tcol, outside_ok in pending:
        y0, y1 = band[key]
        done = False
        for txt in cands:
            if cv.tlen(txt, 11, True) + 8 <= xb - xa:
                cv.text((xa + xb) / 2, (y0 + y1) / 2, txt, 11, True, tcol, anchor="mm")
                done = True
                break
        if done or not outside_ok:
            continue
        for txt in cands:
            ox0, ox1 = xb + 4, xb + 4 + cv.tlen(txt, 11, True)
            if ox1 < W - R and xb - xa > 12 and not any(a < ox1 + 4 and b > ox0 - 2 for a, b in occupied[key]):
                cv.text(ox0, (y0 + y1) / 2, txt, 11, True, INK2, anchor="lm")
                occupied[key].append((ox0, ox1))
                break

    for key, blocks in (("rc16_a", rc_blocks), ("pg_a", pg_blocks)):
        y0, y1 = band[key]
        for st, a, b in sorted(blocks, key=lambda q: ACT_LAYER.index(q[0])):
            xa, xb = max(X(a), L), min(X(b), W - R)
            if xb <= L or xa >= W - R:
                continue
            if xb - xa < 1.5:
                xb = xa + 1.5
            inset = 4 if st in ("other", "waiting", "cooling") else 1   # quiet states thinner
            cv.rect(xa, y0 + inset, xb, y1 - inset, fill=ACT[st])

    # PS-303: safety row, the night's overall status above the mount
    y0, y1 = band["safety"]
    for st, a, b in safety_segments(tl, t0, t1):
        xa, xb = max(X(a), L), min(X(b), W - R)
        if xb <= xa:
            continue
        cv.rect(xa, y0, xb, y1, fill=SAFETY[st])
        hrs = (b - a).total_seconds() / 3600
        tcol = INK2 if st == "unknown" else SURF
        for txt in (f"{SAFETY_LABEL[st]} {hrs:.1f} h", SAFETY_LABEL[st],
                    SAFETY_LABEL[st].split(",")[0]):
            if cv.tlen(txt, 10, True) + 10 < xb - xa:
                cv.text((xa + xb) / 2, (y0 + y1) / 2, txt, 10, True, tcol, anchor="mm")
                break

    # mount row: one state at a time; slews are seconds long, so they get a minimum width
    y0, y1 = band["mount"]
    msegs = [(sg["state"], ts(sg["start"]), ts(sg["end"])) for sg in rows.get("mount") or []]
    for st, a, b in sorted(msegs, key=lambda q: q[0] == "slewing"):
        xa, xb = max(X(a), L), min(X(b), W - R)
        if xb <= L or xa >= W - R or st not in MOUNT:
            continue
        if st == "slewing":
            xm = (xa + xb) / 2
            xa, xb = min(xa, xm - 1.4), max(xb, xm + 1.4)
            cv.rect(xa, y0 - 2, xb, y1 + 2, fill=MOUNT[st])
            continue
        cv.rect(xa, y0, xb, y1, fill=MOUNT[st])
        lab = MOUNT_LABEL.get(st, st)
        tcol = INK if st == "idle" else SURF
        for txt in (lab, lab.split(" (")[0].split(",")[0]):
            if cv.tlen(txt, 10, True) + 10 < xb - xa:
                cv.text((xa + xb) / 2, (y0 + y1) / 2, txt, 10, True, tcol, anchor="mm")
                break
    n_slews = sum(1 for st, a, b in msegs if st == "slewing" and t0 <= a <= t1)
    trk = sum((min(b, t1) - max(a, t0)).total_seconds() for st, a, b in msegs
              if st == "tracking" and b > t0 and a < t1) / 3600
    cv.text(L - 10, y1 + 8, f"{n_slews} slews, {trk:.1f} h tracking", 10, False, MUTED, anchor="rm")
    for a, b in rc_stuck:
        y0, y1 = band["rc16_a"]
        txt = f"AF stuck {int((b - a).total_seconds() // 60)} min"
        if cv.tlen(txt, 10, True) + 6 < X(b) - X(a):
            cv.text((X(a) + X(b)) / 2, (y0 + y1) / 2, txt, 10, True, SURF, anchor="mm")

    # ---------------------------------------------------------- hour grid + axes
    h = t0
    while h <= t1:
        xh = X(h)
        cv.line(xh, BAND_TOP - 5, xh, BAND_TOP - 2, AXIS, 1)
        for p in layout:
            for rig, lab, y0, y1, rng in p[3]:
                cv.line(xh, y0, xh, y1, GRID, 0.6)
        mst = h - timedelta(hours=7)
        cv.line(xh, PLOT_BOT + 2, xh, PLOT_BOT + 7, AXIS, 1)
        cv.text(xh, PLOT_BOT + 10, h.strftime("%H:%M"), 13, False, INK, anchor="ma")
        cv.text(xh, PLOT_BOT + 28, mst.strftime("%H:%M"), 12, False, MUTED, anchor="ma")
        h += timedelta(hours=1)
    cv.text(L - 28, PLOT_BOT + 10, "UTC", 13, True, INK, anchor="ra")
    cv.text(L - 28, PLOT_BOT + 28, "MST", 12, True, MUTED, anchor="ra")

    # ---------------------------------------------------------- metric panels
    def yscale(v, y0, y1, rng, log=False):
        lo, hi = rng
        import math
        if log:
            v, lo, hi = math.log10(max(v, 1e-6)), math.log10(lo), math.log10(hi)
        f = (v - lo) / (hi - lo)
        return y1 - f * (y1 - y0), f

    metric = {"fwhm": "fwhm_arcsec", "ecc": "ecc"}
    for key, title, head, rl in layout:
        cv.text(L - 168, head + 6, title, 15, True, INK)
        for rig, lab, y0, y1, rng in rl:
            if key == "kept":
                _draw_kept(cv, kept_series, X, yscale, lab, y0, y1, rng, t0, t1, W, R)
                continue
            log = key == "sky" and rig == "piggyback"
            field = metric.get(key) or ("sky_e_s" if rig == "piggyback" else "stars")
            cv.text(L - 168, (y0 + y1) / 2 - 8, lab, 13, True, INK, anchor="lm")
            ge, gf = gates.get(rig, (0.65, 5.5))
            note = {"fwhm": f'QA gate {gf:g}"', "ecc": f"QA gate {ge:g}",
                    "sky": "e-/s/px, log" if rig == "piggyback" else "detected"}[key]
            cv.text(L - 168, (y0 + y1) / 2 + 9, note, 11, False, MUTED, anchor="lm")
            cv.line(L, y1, W - R, y1, AXIS, 0.8)
            extra_line = 0
            # y ticks
            if key == "fwhm":
                ticks = [v for v in range(int(rng[0]) + 1, int(rng[1]) + 1) if (v % 2 == 0 or rng[1] - rng[0] < 6)]
                fmt = lambda v: f'{v}"'
            elif key == "ecc":
                ticks = [0.3, 0.5, 0.7, 0.9] if rng[1] > 0.9 else [0.2, 0.4, 0.6, 0.8]
                fmt = lambda v: f"{v:.1f}"
            elif log:
                ticks = [0.5, 1, 2, 5]
                fmt = lambda v: f"{v:g}"
            else:
                ticks = [100, 200, 300, 400]
                fmt = lambda v: f"{v}"
            for v in ticks:
                yv, f = yscale(v, y0, y1, rng, log)
                if 0 <= f <= 1:
                    cv.line(L, yv, W - R, yv, GRID, 0.6)
                    cv.text(L - 6, yv, fmt(v), 11, False, MUTED, anchor="rm")
            # autofocus rules (this rig)
            for t in (rc_af if rig == "rc16" else pg_af):
                if t0 < t < t1:
                    cv.line(X(t), y0, X(t), y1, AF_LINE, 1.6)
            # gate line
            gv = {"fwhm": gf, "ecc": ge}.get(key)
            if gv is not None:
                yv, f = yscale(gv, y0, y1, rng)
                if 0 <= f <= 1:
                    cv.dashed_h(L, W - R, yv, INK2, width=1.1)
                    g_lab = f'gate {gv:g}"' if key == "fwhm" else f"gate {gv:g}"
                    tw = cv.tlen(g_lab, 11, True)
                    cv.rect(W - R - tw - 8, yv - 15, W - R - 1, yv - 2, fill=SURF)
                    cv.text(W - R - 4, yv - 3, g_lab, 11, True, INK2, anchor="rd")
                else:
                    cv.text(L - 168, (y0 + y1) / 2 + 23, "off scale, all subs under it",
                            11, False, MUTED, anchor="lm")
                    extra_line = 14
            if key == "sky" and rig == "rc16":
                yv, _ = yscale(400, y0, y1, rng)
                cv.text(W - R - 4, yv - 2, "400 = detection cap", 11, False, MUTED, anchor="rd")
            # markers: tests first (behind), then science; rejected on top
            rs = [s for s in subs if s["rig"] == rig and s.get(field) is not None]
            order = {"kept": 1, "borderline": 2, "rejected": 3}
            rs.sort(key=lambda s: (0 if s.get("test") else 1, order[s["_cls"]]))
            clipped = 0
            for s in rs:
                mid = ts(s["start_utc"]) + (ts(s.get("end_utc") or s["start_utc"]) - ts(s["start_utc"])) / 2
                if not (t0 <= mid <= t1):
                    continue
                v = float(s[field])
                yv, f = yscale(v, y0, y1, rng, log)
                over = f > 1
                if f > 1:
                    yv = y0 + 1
                    clipped += 1
                elif f < 0:
                    yv = y1 - 1
                cv.marker(X(mid), yv, FILTER_SHAPE.get(s.get("filter"), "circle"),
                          3.2 if s.get("test") else 4.4, QA[s["_cls"]],
                          hollow=bool(s.get("test")), bar=s["_cls"] == "rejected")
            if clipped:
                unit = chr(34) if key == "fwhm" else ""
                cv.text(L - 168, (y0 + y1) / 2 + 23 + extra_line, f"{clipped} over {rng[1]:g}{unit} pinned at top",
                        11, False, MUTED, anchor="lm")

    # ---------------------------------------------------------- annotations
    def row_y(key, rig):
        for k, _, _, rl in layout:
            if k == key:
                for rg, _, y0, y1, _ in rl:
                    if rg == rig:
                        return y0, y1
    # direct callouts inside the panels (selective)
    callouts = []
    for c_ in notes.get("callouts", []):
        row = {"stars": "sky"}.get(c_.get("row", "fwhm"), c_.get("row", "fwhm"))
        rig = c_.get("rig", "rc16")
        if c_.get("row") == "stars":
            rig = "rc16"
        yy = row_y(row, rig)
        if yy:
            tw = cv.tlen(c_["text"], 11)
            x = min(max(L + 4, X(ts(c_["at"])) - tw / 2), W - R - tw - 6)
            callouts.append((x, yy[0] + 3, c_["text"]))
    pgs = sorted((s for s in subs if s["rig"] == "piggyback" and s.get("sky_e_s")), key=lambda s: s["start_utc"])
    for prev, s in zip(pgs, pgs[1:]):
        if s["sky_e_s"] > 2 * prev["sky_e_s"]:
            t = ts(s["start_utc"])
            y0, y1 = row_y("sky", "piggyback")
            txt = f"{t:%H:%M} sky x{s['sky_e_s'] / prev['sky_e_s']:.1f} ({s.get('target') or 'next field'})"
            callouts.append((X(t) - cv.tlen(txt, 11) - 10, y0 + 3, txt))
            break

    # event rules + staggered labels
    placed = []
    for t, lab in events:
        if not (t0 <= t <= t1):
            continue
        xe = X(t)
        quiet = lab in ("dusk", "dawn")
        if quiet:
            txt = f"{lab} {t:%H:%M}"
            if xe + cv.tlen(txt, 11) + 4 > W - R:
                cv.text(W - R, BAND_TOP - 6, txt, 11, False, MUTED, anchor="rd")
            else:
                cv.text(xe + 3, BAND_TOP - 6, txt, 11, False, MUTED, anchor="ld")
            continue
        txt = f"{lab} {t:%H:%M}" if quiet else f"{t:%H:%M} {lab}"
        tw = cv.tlen(txt, 12, not quiet) + 4
        if xe + tw > W - R:                      # flip to the left of its rule at the right edge
            xa_, xb_ = xe - tw - 4, xe
        else:
            xa_, xb_ = xe, xe + tw
        lvl = 0
        while any(l == lvl and not (xb_ + 6 < a or xa_ > b + 6) for l, a, b in placed):
            lvl += 1
        placed.append((lvl, xa_, xb_))
        ly = ANN_Y + lvl * 17
        if not quiet:
            cv.line(xe, ly + 2, xe, PLOT_BOT, EVENT_LINE, 0.9)
        cv.text(xa_ + 4 if xb_ != xe else xe - 4, ly, txt, 12, not quiet, MUTED if quiet else INK,
                anchor="la" if xb_ != xe else "ra")

    for x, yv, txt in callouts:
        tw = cv.tlen(txt, 11)
        cv.rect(x - 2, yv - 1, x + tw + 3, yv + 14, fill=SURF)
        cv.text(x, yv, txt, 11, False, INK2)

    cv.text(L - 168, H - 18,
            "Each marker is one sub at its mid-exposure time. Gates are each rig's own QA limits (RC16 and Piggy-600 plate scales differ). "
            "RC16 narrowband sky reads near zero, so the sky row is the broadband Piggy-600. "
            "FWHM rows widen to fit a soft night.", 11, False, MUTED)
    cv.im.save(out_path, optimize=True)
    return counts


def draw_night(date, out_dir, api="", notes=None, run_json=None, timeline_json=None):
    """Fetch (or read) the night and draw it; returns (png path, counts)."""
    if not (api or (run_json and timeline_json)):
        raise ValueError("need the scope URL (api) or both run_json and timeline_json")
    base = (api or "").rstrip("/")
    run = get_json(run_json or f"{base}/api/runs/{date}", bool(run_json))
    tl = get_json(timeline_json or f"{base}/api/runs/{date}/timeline", bool(timeline_json))
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, f"night_overview_{date}.png")
    return out, render(run, tl, date, out, notes)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("date")
    ap.add_argument("out")
    ap.add_argument("--api", default="", help="scope base URL (PS_DEPLOY_URL)")
    ap.add_argument("--notes", help="JSON file with the night's annotations (see the docstring)")
    ap.add_argument("--run-json")
    ap.add_argument("--timeline-json")
    a = ap.parse_args()
    notes = json.load(open(a.notes, encoding="utf-8")) if a.notes else None
    out, c = draw_night(a.date, a.out, a.api, notes, a.run_json, a.timeline_json)
    print(out, json.dumps(c))


if __name__ == "__main__":
    main()
