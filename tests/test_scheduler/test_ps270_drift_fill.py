"""PS-270 fix, night 2026-12-06: the gap drift test "Tracking test Dawn
(Beehive)" had the dawn gap 11:16-12:38Z (82 min). Its ladder (3 x
30/60/120/300 s L, about 34 min) ended about 11:42Z and NINA #1's end of
night park ran with 56 min of dark left, while the Piggy-600 shot trailed
subs on the parked mount.

Fix: what is left of the gap after the ladder becomes tracking_test_fill_s,
and the container shoots the longest length until the handoff / loop end
(TimeCondition guards end it; the count only bounds it)."""
import json
from datetime import datetime

from photonscript.scheduler import nina_sequence_json as nsj
from photonscript.scheduler import target_planner as tp
from photonscript.shared.config import PhotonScriptConfig
from photonscript.shared.models import NinaSequenceTarget

from tests.test_scheduler.test_1121_gap_fill import (  # noqa: F401
    _cfg, _clear_cache, _cls, _drift_plan, _walk)

GAP0 = datetime(2026, 12, 7, 11, 16)
DAWN = datetime(2026, 12, 7, 12, 38)
LADDER = [30.0, 60.0, 120.0, 300.0]


def _t(name, a, b, ra):
    t = NinaSequenceTarget(name=name, ra_hours=ra, dec_degrees=40.0,
                           exposures=[])
    t.window_start_utc, t.window_end_utc = a, b
    return t


def _gap_row(a, b):
    return {"gap_start_utc": f"{a:%Y-%m-%dT%H:%M:%S}Z",
            "gap_end_utc": f"{b:%Y-%m-%dT%H:%M:%S}Z",
            "gap_h": round((b - a).total_seconds() / 3600, 2),
            "target": None, "reason": "none"}


def _tail_drift(g0, g1=DAWN):
    """NGC 1514 ends at g0, the open tail gap runs to dawn."""
    prev = _t("NGC 1514", datetime(2026, 12, 7, 9, 57), g0, 4.15)
    prev.handoff_utc = None
    info = {"gap_fill": [_gap_row(g0, g1)]}
    cfg = PhotonScriptConfig(_env_file=None)
    out = tp.gap_drift([prev], info, cfg, end=g1, guided=False)
    assert len(out) == 2 and out[1].tracking_test
    return prev, out[1], info["gap_fill"][0]


def test_1206_dawn_gap_is_filled_to_dawn():
    prev, dt, row = _tail_drift(GAP0)
    est = nsj.tracking_test_duration_s(1, LADDER, 3)
    gap_s = (DAWN - GAP0).total_seconds()
    assert dt.name.startswith("Tracking test Dawn (")
    assert dt.tracking_test_exposures == LADDER and dt.tracking_test_repeats == 3
    # the ladder is still the same 34 min; the other ~48 min are the fill
    assert round(est / 60) == 34 == row["est_minutes"]
    assert dt.tracking_test_fill_s == gap_s - est
    assert 47 * 60 < dt.tracking_test_fill_s < 49 * 60
    assert row["fill"] == "300s L until 12:38Z (~48 min)"
    # last target of the night: the loop end (dawn) stops it, no handoff
    assert dt.handoff_utc is None
    assert prev.handoff_utc == prev.window_end_utc == GAP0
    # the field is placed for the whole run: up and on one side throughout
    assert min(row["alt_start_deg"], row["alt_end_deg"]) >= 35
    assert (row["ha_start_h"] > 0) == (row["ha_end_h"] > 0)
    # enough 300 s subs to reach dawn; the TimeCondition ends it
    n = nsj.tracking_test_fill_count(dt)
    assert n * (300 + nsj._TT_DOWNLOAD_S) >= dt.tracking_test_fill_s


def test_a_gap_the_ladder_fills_gets_no_fill():
    """The 11-21 tail (40 min): ladder 34 min, 6 min left, under one 300 s
    sub plus the margin: unchanged."""
    _p, dt, row = _tail_drift(datetime(2026, 12, 7, 11, 58))
    assert dt.tracking_test_repeats == 3
    assert dt.tracking_test_fill_s == 0.0
    assert row["fill"] is None
    assert nsj.tracking_test_fill_count(dt) == 0


def test_a_one_hour_gap_fills_the_rest():
    _p, dt, row = _tail_drift(datetime(2026, 12, 7, 11, 38))
    assert dt.tracking_test_repeats == 3
    assert 24 * 60 < dt.tracking_test_fill_s < 27 * 60
    assert row["fill"].startswith("300s L until 12:38Z")


def test_fill_count():
    t = NinaSequenceTarget(name="Tracking test Dawn (M 44)", ra_hours=8.7,
                           dec_degrees=19.7, tracking_test=True,
                           tracking_test_exposures=[30, 300])
    assert nsj.tracking_test_fill_count(t) == 0
    t.tracking_test_fill_s = 200.0          # under one 300 s sub
    assert nsj.tracking_test_fill_count(t) == 0
    t.tracking_test_fill_s = 306.0
    assert nsj.tracking_test_fill_count(t) == 2
    t.tracking_test_fill_s = 2880.0
    assert nsj.tracking_test_fill_count(t) == 10


def _fill_smart(box, name):
    ladder = next(d for d in _walk(box)
                  if d.get("Name") == f"{name} unguided ladder")
    smart = [d for d in _walk(ladder) if _cls(d) == "SmartExposure"]
    exps = [next(x["ExposureTime"] for x in _walk(s)
                 if _cls(x) == "TakeExposure") for s in smart]
    iters = [next(c["Iterations"] for c in _walk(s)
                  if _cls(c) == "LoopCondition") for s in smart]
    return smart, exps, iters


def test_fill_in_the_nina_night(tmp_path, monkeypatch):
    """The generated night: after the 3x ladder one more 300 s L
    SmartExposure guarded by Safety and the loop end TimeCondition; lint has
    no ERRORs and the dispatch gate passes."""
    from photonscript.scheduler import dispatch_gate
    from photonscript.scheduler.nina_sequence import build_sequence_for_night
    from photonscript.scheduler.sequence_lint import lint
    _c, ts, _info = _drift_plan(tmp_path, monkeypatch)
    dt = ts[-1]
    assert dt.tracking_test and dt.handoff_utc is None
    dt.tracking_test_fill_s = 2880.0        # as on 12-06
    doc = json.loads(nsj.generate_nina_json(build_sequence_for_night("t", ts)))
    box = next(d for d in _walk(doc) if _cls(d) == "DeepSkyObjectContainer"
               and d["Name"] == dt.name)
    smart, exps, iters = _fill_smart(box, dt.name)
    assert exps == LADDER + [300.0]
    assert iters == [3, 3, 3, 3, nsj.tracking_test_fill_count(dt)]
    fill = smart[-1]
    conds = [_cls(c) for c in fill["Conditions"]["$values"]]
    assert conds[0] == "LoopCondition"
    assert "SafetyMonitorCondition" in conds and "TimeCondition" in conds
    flt = [x for x in _walk(fill) if _cls(x) == "SwitchFilter"]
    assert flt and all(x["Filter"]["_name"] == "L" for x in flt)
    assert not any(_cls(d) == "StartGuiding" for d in _walk(box))
    assert "PS-270 fill" in json.dumps(box)
    res = lint(doc, guided=False)
    assert not [f for f in res.findings if f.level == "ERROR"], res.findings
    gate = dispatch_gate.check(doc, guided=False)
    assert gate["ok"], gate


def test_mid_night_fill_ends_at_the_handoff(tmp_path, monkeypatch):
    """A mid-night drift test: the fill carries the handoff TimeCondition."""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(nsj, "_gen_cfg_cache", cfg)
    t = NinaSequenceTarget(name="Tracking test Gap 0600Z (M 36)", ra_hours=5.6,
                           dec_degrees=34.1, tracking_test=True,
                           tracking_test_filters=["L"],
                           tracking_test_exposures=[30, 60],
                           tracking_test_repeats=1,
                           tracking_test_note=tp.GAP_DRIFT_NOTE,
                           tracking_test_fill_s=1200.0)
    t.handoff_utc = datetime(2026, 11, 22, 7, 0)   # 00:00 MST
    box = nsj._build_tracking_test_container(t, 30.0, None, None, None)
    smart, exps, iters = _fill_smart(box, t.name)
    assert exps == [30.0, 60.0, 60.0]
    assert iters[-1] == nsj.tracking_test_fill_count(t) == 19
    times = [(c["Hours"], c["Minutes"]) for c in _walk(smart[-1])
             if _cls(c) == "TimeCondition"]
    assert (0, 0) in times


def test_no_fill_without_a_time_guard(tmp_path, monkeypatch):
    """The dusk / standalone test (no handoff, no loop end) never gets an
    unbounded fill, even with tracking_test_fill_s set."""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(nsj, "_gen_cfg_cache", cfg)
    t = NinaSequenceTarget(name="Tracking test Heart Nebula", ra_hours=2.5,
                           dec_degrees=61.5, tracking_test=True,
                           tracking_test_filters=["L"],
                           tracking_test_exposures=[30, 60],
                           tracking_test_repeats=1,
                           tracking_test_fill_s=1200.0)
    box = nsj._build_tracking_test_container(t, 30.0, None, None, None)
    _s, exps, _i = _fill_smart(box, t.name)
    assert exps == [30.0, 60.0]
    t.tracking_test_fill_s = 0.0
    _s, exps, _i = _fill_smart(
        nsj._build_tracking_test_container(t, 30.0, None, None,
                                           ("DawnProvider", 0)), t.name)
    assert exps == [30.0, 60.0]
