"""PS-311: RC16 elongation probe. Refocus, then double the exposure.

Jeremy, 2026-12-09: "When we get into a place where we're 0.65 or 0.75,
I think what we should do is double the exposure and see what actually
happens", plus a focus test first, so the causes get eliminated one at a
time instead of argued about.

The PS-270 gap ladder already shoots 30 to 300 s every night, but on a
different field at a different time. Its history (2026-10-24 to 12-08)
shows two kinds of bad night: ecc that grows with the sub length (11-26:
0.35 at 30 s, 0.63 at 240 s: tracking-like) and ecc already high at 30 s
(11-27, 11-30, 12-08: not drift). This probe asks the question on the
subs that are failing, at the moment they fail:

    trigger   the last night_pilot_probe_window RC16 lights on one
              target and length (any of the filters they cycle) have a median ecc in the band [ecc gate,
              night_pilot_probe_ecc_hi) and enough stars (clouds are not
              elongation)
    step 1    autofocus (PS-314): a restart after the current sub whose
              start AF the re-entry gate must RUN (force_af), confirmed
              from NINA #1's event history (af_result: any good AF that
              finishes after the probe starts, NINA's own included)
    step 2    night_pilot_probe_subs subs on the target at a normal length
              after the AF, in any one filter (the re-plan picks the
              filter). Round now (under the gate and ECC_BETTER below the
              trigger): verdict "focus", stop
    step 3    a tonight-only goal override: every RC16 filter of the
              target to 2x its own length (capped by
              night_pilot_probe_max_s and, unguided, by the unguided cap),
              restart after the sub, night_pilot_probe_subs subs in one
              filter (the base filter first), then the lengths go back and
              the RC16 restarts again
    start     only when the target's plan window leaves need_min for the
              whole probe (PS-314: 12-13 and 12-14 the plan moved on to
              the next target after one 2x sub)
    cap       PS-314 (Jeremy, 2026-12-19: "Exempt"): the 2x subs are exempt
              from unguided_max_exposure_s while the double phase runs
              (cap_exempt, read by target_planner.cap_unguided); 2x is
              taken of the length actually shot (the capped one), so a
              60 s cap gives 2 subs at 120 s. Everything else stays capped.
    verdict   the median trail of the 2x subs over the 1x subs
              (optics_vs_tracking.trail_arcsec; the pixel scale cancels):
              FLAT_RATIO_MAX (1.3) or more = "tracking" (the trail grows
              with time), under = "not_tracking" (optics, wind or seeing:
              a fixed stretch)

Pure functions here; the night pilot (night_pilot.probe) runs the steps.
Each finished probe is one line in <data_dir>/elong_probe.jsonl, so the
tally across nights says which cause keeps coming back.
"""
from __future__ import annotations

import json
import logging
import statistics
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from photonscript.scheduler.optics_vs_tracking import FLAT_RATIO_MAX, trail_arcsec

logger = logging.getLogger(__name__)

MODES = ("off", "advise", "act")
ECC_BETTER = 0.05          # a refocus that drops the median ecc this much
DOUBLE_MIN_RATIO = 1.8     # the long subs must be at least this x the base
# PS-314: the probe's AF and its time budget
RESTART_MIN = 12.0         # a restart: re-dispatch, slew, start AF, center
AF_SLACK_MIN = 10.0        # an AF that started this long before the probe counts
AF_WAIT_MIN = 30.0         # no AF finished by then (past the current sub): go on
VERDICT_TEXT = {
    "focus": "focus: the refocus alone made the stars round",
    "tracking": "tracking: the stretch grew with the longer subs",
    "not_tracking": ("not tracking: the stretch stayed the same at 2x "
                     "(optics, wind or seeing)"),
    "incomplete": "incomplete: the probe could not finish",
}


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None


def _med(xs, nd=3):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), nd) if xs else None


def own_mode(cfg) -> str:
    m = str(getattr(cfg, "night_pilot_probe_mode", "act") or "act").strip().lower()
    return m if m in MODES else "advise"


def mode(cfg) -> str:
    """The probe's own switch capped by night_pilot_mode."""
    pm = str(getattr(cfg, "night_pilot_mode", "act") or "act").strip().lower()
    m = own_mode(cfg)
    if pm == "off" or m == "off":
        return "off"
    if pm == "advise":
        return "advise"
    return m


def settings(cfg) -> dict:
    def f(k, d):
        v = _num(getattr(cfg, k, d))
        return d if v is None else v
    return {
        "gate": f("quality_eccentricity_max", 0.65),
        "ecc_hi": f("night_pilot_probe_ecc_hi", 0.80),
        "window": max(2, int(f("night_pilot_probe_window", 3))),
        "subs": max(1, int(f("night_pilot_probe_subs", 2))),
        "max_s": f("night_pilot_probe_max_s", 900.0),
        "per_night": max(0, int(f("night_pilot_probe_per_night", 1))),
        "min_stars": int(f("night_pilot_ladder_min_stars", 30)),
        "unguided_cap": f("unguided_max_exposure_s", 0.0),
    }


def _exp(r):
    return _num(r.get("exp_s") or r.get("exposure"))


def _same(a, b) -> bool:
    return a is not None and b is not None and abs(float(a) - float(b)) < 0.5


def lights(subs: list[dict]) -> list[dict]:
    """The RC16's measured lights, oldest first (sub_ladder's filter)."""
    from photonscript.scheduler import sub_ladder as sl
    return sl.rig_lights(subs, "rc16")


def double_length(cfg, base_s: float, guided: bool = False) -> tuple[float | None, str]:
    """(the probe's long length, why not). 2x the base, capped by
    night_pilot_probe_max_s only: PS-314 exempts the probe's 2x subs from
    the unguided cap (cap_exempt keeps cap_unguided from splitting them).
    `guided` is kept for the callers."""
    s = settings(cfg)
    want = 2.0 * float(base_s)
    cap = s["max_s"] if s["max_s"] > 0 else want
    to = min(want, cap)
    if to < DOUBLE_MIN_RATIO * float(base_s) - 0.5:
        return None, (f"2x {base_s:g} s is over the {cap:g} s cap; "
                      f"{to:g} s is too close to {base_s:g} s to tell")
    return round(to), ""


def trigger(cfg, subs: list[dict], *, guided: bool = False) -> dict:
    """Should a probe start? {start: bool, why, and when it starts: target,
    filter, base_s, double_s, pre_ecc, pre_hfr, n}."""
    from photonscript.scheduler import sub_ladder as sl
    s = settings(cfg)
    rows = lights(subs)
    if len(rows) < s["window"]:
        return {"start": False, "why": "too few RC16 subs yet"}
    last = rows[-s["window"]:]
    tk = {sl._tkey(r.get("target")) for r in last}
    fl = {str(r.get("filter") or "") for r in last}
    ex = {round(_exp(r) or 0) for r in last}
    if len(tk) > 1 or len(ex) > 1:
        return {"start": False, "why": "the last subs mix targets or lengths"}
    eccs = [_num(r.get("ecc")) for r in last]
    ecc = _med(eccs)
    stars = _med([_num(r.get("stars")) for r in last], 0)
    out = {"target": last[-1].get("target"),
           "filter": "/".join(sorted(f for f in fl if f)) or None,
           "filters": sorted(f for f in fl if f),
           "base_s": float(_exp(last[-1])), "pre_ecc": ecc,
           "pre_hfr": _med([_num(r.get("hfr")) for r in last]),
           "n": len(last), "stars": stars}
    if ecc is None:
        return {**out, "start": False, "why": "no ecc measured"}
    if stars is not None and stars < s["min_stars"]:
        return {**out, "start": False, "why": f"only {stars:g} stars (clouds?)"}
    if not s["gate"] <= ecc < s["ecc_hi"]:
        return {**out, "start": False,
                "why": f"median ecc {ecc:.2f} outside {s['gate']:.2f} to {s['ecc_hi']:.2f}"}
    to, why = double_length(cfg, out["base_s"], guided)
    if to is None:
        return {**out, "start": False, "why": why}
    return {**out, "start": True, "double_s": to,
            "why": (f"last {len(last)} RC16 subs at {out['base_s']:g} s median "
                    f"ecc {ecc:.2f} (gate {s['gate']:.2f})")}


def phase_rows(subs: list[dict], since: datetime | None, filt, exp_s) -> list[dict]:
    """RC16 lights that started after `since` at this length, in one of
    the probe's filters (a list, or one name; "L/R" style joined names
    too: an LRGB cycle that shoots one sub per filter)."""
    from photonscript.shared.sub_time import sub_start
    if isinstance(filt, (list, tuple, set)):
        fs = {str(f) for f in filt}
    else:
        fs = set(str(filt or "").split("/"))
    out = []
    for r in lights(subs):
        if since is not None and (sub_start(r) is None or sub_start(r) < since):
            continue
        if str(r.get("filter") or "") not in fs or not _same(_exp(r), exp_s):
            continue
        out.append(r)
    return out


def target_rows(subs: list[dict], since: datetime | None, target,
                lengths: dict | None = None) -> list[dict]:
    """PS-314: RC16 lights on `target` that started at or after `since`,
    any filter; with `lengths` ({filter: s}) only those filters at those
    lengths (the probe's 2x overrides)."""
    from photonscript.scheduler import sub_ladder as sl
    from photonscript.shared.sub_time import sub_start
    tk = sl._tkey(target)
    out = []
    for r in lights(subs):
        if sl._tkey(r.get("target")) != tk:
            continue
        if since is not None and (sub_start(r) is None or sub_start(r) < since):
            continue
        if lengths is not None:
            want = lengths.get(str(r.get("filter") or ""))
            if want is None or not _same(_exp(r), want):
                continue
        out.append(r)
    return out


def groups(rows: list[dict]) -> dict:
    """{(filter, length): rows, oldest first}: one probe phase counts subs
    of one filter at one length."""
    out: dict = {}
    for r in rows:
        out.setdefault((str(r.get("filter") or ""), round(_exp(r) or 0)), []).append(r)
    return out


def complete_group(rows: list[dict], n: int, prefer=None):
    """(filter, length, the first n rows) of the group that holds n subs:
    a group in `prefer` (filter names) first, else the one that completed
    first. (None, None, []) while none is complete."""
    from photonscript.shared.sub_time import sub_start
    full = [(k, v[:n]) for k, v in groups(rows).items() if len(v) >= n]
    if not full:
        return None, None, []
    pref = {str(f) for f in prefer or []}
    mine = [kv for kv in full if kv[0][0] in pref]
    pick = mine or full

    def done_t(kv):
        t = sub_start(kv[1][-1])
        return t or datetime.max
    (filt, length), rows_ = min(pick, key=done_t)
    return filt, float(length), rows_


def shot_lengths(cfg, lengths: dict, guided: bool = False) -> dict:
    """PS-314: {filter: the length NINA shoots}: on an unguided night the
    goal length capped by unguided_max_exposure_s (cap_unguided splits
    longer subs), else the goal length."""
    cap = settings(cfg)["unguided_cap"]
    out = {}
    for f, v in (lengths or {}).items():
        x = _num(v)
        if not x:
            continue
        out[str(f)] = min(x, cap) if (not guided and cap > 0) else x
    return out


def double_lengths(cfg, lengths: dict, guided: bool = False) -> tuple[dict, dict]:
    """PS-314: ({filter: 2x its length}, {filter: why not}) for every RC16
    filter of the target (12-09 only OIII went to 480 s and the re-plan
    shot Ha 240 s for an hour)."""
    to, why = {}, {}
    for f, s in (lengths or {}).items():
        x = _num(s)
        if not x:
            continue
        d, w = double_length(cfg, x, guided)
        if d is None:
            why[str(f)] = w
        else:
            to[str(f)] = float(d)
    return to, why


# --------------------------------------------------------------------------
# PS-314: the 2x subs are exempt from the unguided cap (double phase only)
# --------------------------------------------------------------------------

# None: not known in this process yet (a service restart): the night
# pilot's state file says; {}: no probe in its double phase. The night
# pilot sets it before the 2x restart and clears it before the restore
# restart, so a re-plan inside the restart call sees the right one.
_EXEMPT: dict | None = None


def set_exempt(target, doubles: dict) -> None:
    from photonscript.scheduler import sub_ladder as sl
    global _EXEMPT
    _EXEMPT = {sl._tkey(target): {str(k): float(v) for k, v in (doubles or {}).items()}}


def clear_exempt() -> None:
    global _EXEMPT
    _EXEMPT = {}


def _exempt_from_state(cfg, now: datetime | None) -> dict:
    from photonscript.scheduler import night_pilot as npil
    from photonscript.scheduler import sub_ladder as sl
    from photonscript.shared.phd2_store import night_of
    now = now or datetime.utcnow()
    try:
        st = npil.load_state(cfg, night_of(cfg, now))
    except Exception:  # noqa: BLE001
        return {}
    r = npil.probe_active(st)
    if (r is None or r.get("phase") != "double" or r.get("restored")
            or not r.get("doubles")):
        return {}
    return {sl._tkey(r.get("target")): {str(k): float(v)
                                       for k, v in r["doubles"].items()}}


def cap_exempt(cfg, now: datetime | None = None) -> dict:
    """{target key: {filter: the probe's 2x length}} that cap_unguided
    leaves alone: the probe in its double phase, else {}. Never raises."""
    try:
        if _EXEMPT is not None:
            return {k: dict(v) for k, v in _EXEMPT.items()}
        return _exempt_from_state(cfg, now)
    except Exception:  # noqa: BLE001
        return {}


def need_min(cfg, base_s: float, double_s: float) -> float:
    """Minutes the whole probe needs on one target: the current sub, the
    AF restart, the base subs, the current sub again, the 2x restart and
    the 2x subs."""
    n = settings(cfg)["subs"]
    return ((2 * base_s + n * (base_s + 60) + n * (double_s + 60)) / 60.0
            + 2 * RESTART_MIN)


def double_need_min(cfg, base_s: float, double_s: float) -> float:
    """Minutes the 2x phase needs from its restart request."""
    n = settings(cfg)["subs"]
    return (base_s + n * (double_s + 60)) / 60.0 + RESTART_MIN


def window_left_min(plan, target, now: datetime) -> float | None:
    """Minutes left in tonight's plan window for `target` (the window that
    holds `now`), None when the plan says nothing (no plan, no window)."""
    from photonscript.scheduler import sub_ladder as sl
    from photonscript.scheduler.af_stall import parse_time
    tk = sl._tkey(target)
    rows = plan.get("targets") if isinstance(plan, dict) else None
    for t in rows or []:
        if not isinstance(t, dict) or sl._tkey(t.get("name")) != tk:
            continue
        a = parse_time(t.get("window_start_utc"))
        b = parse_time(t.get("window_end_utc"))
        if b is None or (a is not None and a > now) or b <= now:
            continue
        return round((b - now).total_seconds() / 60.0, 1)
    return None


def af_result(events, t0: datetime, cfg=None, now: datetime | None = None) -> dict | None:
    """PS-314: the NINA #1 autofocus that answers the probe, from its event
    history: the first run that started at most AF_SLACK_MIN before t0 and
    did not end before t0 (NINA's own block AF counts, as does the forced
    start AF). {"state": ok | bad | cut | open, "start", "end", "points",
    "failed_event"}: the first ok run, else the newest other; None when
    no such run yet."""
    from photonscript.scheduler.af_stall import af_runs, judge
    from photonscript.scheduler.stuck_loop import event_time
    rows = []
    for e in events if isinstance(events, list) else []:
        if not isinstance(e, dict):
            continue
        t = event_time(cfg, e.get("Time"))
        if t is not None:
            rows.append({**e, "Time": t.isoformat()})
    lo = t0 - timedelta(minutes=AF_SLACK_MIN)
    found = None
    for r in af_runs(rows):
        if r["start"] < lo:
            continue
        end = r.get("end")
        if end is not None and end < t0:
            continue
        v = judge(r, 3, now)
        out = {"state": v, "start": r["start"], "end": end or r.get("last_t"),
               "points": r.get("points"), "failed_event": r.get("failed_event")}
        if v == "ok":
            return out
        found = out
    return found


def summarize(rows: list[dict]) -> dict:
    """Medians of a set of subs: ecc, hfr, the trail in pixels (scale 1:
    only the ratio matters), n and the filter(s)."""
    tr = [trail_arcsec(_num(r.get("hfr")), _num(r.get("ecc")), 1.0) for r in rows]
    fs = sorted({str(r.get("filter") or "") for r in rows} - {""})
    return {"n": len(rows), "ecc": _med([_num(r.get("ecc")) for r in rows]),
            "hfr": _med([_num(r.get("hfr")) for r in rows]),
            "trail_px": _med(tr, 2), "filter": "/".join(fs) or None}


def focus_fixed(cfg, pre_ecc, base: dict) -> bool:
    e = base.get("ecc")
    if e is None or pre_ecc is None:
        return False
    return e < settings(cfg)["gate"] and pre_ecc - e >= ECC_BETTER


def verdict(base: dict, dbl: dict) -> dict:
    """tracking | not_tracking | incomplete, with the trail ratio."""
    a, b = base.get("trail_px"), dbl.get("trail_px")
    if not a or b is None or not base.get("n") or not dbl.get("n"):
        return {"verdict": "incomplete", "ratio": None}
    ratio = round(b / a, 2)
    return {"verdict": "tracking" if ratio >= FLAT_RATIO_MAX else "not_tracking",
            "ratio": ratio}


def result_text(r: dict) -> str:
    """One line for the story push and the morning report."""
    v = r.get("verdict") or "incomplete"
    bits = [f"RC16 elongation probe on {r.get('target')} {r.get('filter')}: "
            f"{VERDICT_TEXT.get(v, v)}"]
    pre, base, dbl = r.get("pre_ecc"), r.get("base") or {}, r.get("double") or {}
    nums = []
    if pre is not None:
        nums.append(f"before AF ecc {pre:.2f}")
    if base.get("ecc") is not None:
        nums.append(f"after AF {r.get('base_s', 0):g} s ecc {base['ecc']:.2f}")
    if dbl.get("ecc") is not None:
        nums.append(f"{r.get('double_s', 0):g} s ecc {dbl['ecc']:.2f}")
    if r.get("ratio") is not None:
        nums.append(f"trail x{r['ratio']:.2f}")
    if (base.get("filter") and dbl.get("filter")
            and base["filter"] != dbl["filter"]):
        nums.append(f"{base['filter']} base vs {dbl['filter']} 2x subs")
    if r.get("af") and not r["af"].get("ok"):
        nums.append("AF did not finish")
    if r.get("why_incomplete"):
        nums.append(r["why_incomplete"])
    if nums:
        bits.append(" (" + ", ".join(nums) + ")")
    return "".join(bits)


# --------------------------------------------------------------------------
# history across nights
# --------------------------------------------------------------------------

def history_path(cfg) -> Path:
    return Path(cfg.data_dir) / "elong_probe.jsonl"


def append(cfg, rec: dict) -> None:
    p = history_path(cfg)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str) + "\n")
    except OSError as e:
        logger.warning("elongation probe history not written: %s", e)


def history(cfg, limit: int = 30) -> list[dict]:
    p = history_path(cfg)
    out = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return out[-max(1, int(limit)):]


def tally(rows: list[dict]) -> dict:
    """Counts per verdict and one line: which cause keeps coming back."""
    c = Counter(r.get("verdict") or "incomplete" for r in rows)
    done = sum(v for k, v in c.items() if k != "incomplete")
    if not done:
        line = "no finished RC16 elongation probe yet"
    else:
        top, n = max(((k, v) for k, v in c.items() if k != "incomplete"),
                     key=lambda kv: kv[1])
        line = (f"RC16 elongation probes: {done} finished; most often "
                f"{top.replace('_', ' ')} ({n} of {done})")
    return {"counts": dict(c), "finished": done, "line": line}
