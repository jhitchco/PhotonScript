"""PS-311: RC16 elongation probe (scheduler/elong_probe.py + night_pilot.probe).

When the RC16's last subs sit between the ecc gate and the probe's upper
ecc: autofocus, 2 subs at the length, 2 at double the length, put the
length back; verdict focus / tracking / not tracking, kept across nights.
"""
import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest

from photonscript.scheduler import elong_probe as ep
from photonscript.scheduler import night_pilot as npil
from photonscript.scheduler import reentry
from photonscript.shared.night_events import events_path
from photonscript.shared.phd2_store import read_jsonl

from tests.test_scheduler.test_sub_ladder import (HEART, NIGHT, T, FakeArmer,
                                                  FakeIO, _cfg, _run, _sub)


@pytest.fixture(autouse=True)
def _exempt_reset(monkeypatch):
    """PS-314: the probe's cap exemption is module state; each test starts
    with none known and the import-time value comes back afterwards."""
    monkeypatch.setattr(ep, "_EXEMPT", {})


def cfg_(tmp_path, **kw):
    kw.setdefault("night_pilot_ladder_mode", "off")
    kw.setdefault("quality_eccentricity_max", 0.65)
    kw.setdefault("unguided_max_exposure_s", 900.0)
    kw.setdefault("piggyback_enabled", False)
    return _cfg(tmp_path, **kw)


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def af_events(hm, ok=True, points=6):
    """NINA #1 event-history rows of one autofocus starting at hm."""
    t = T(hm) if isinstance(hm, str) else hm
    ev = [{"Event": "AUTOFOCUS-STARTING", "Time": _iso(t)}]
    for i in range(points):
        ev.append({"Event": "AUTOFOCUS-POINT-ADDED",
                   "Time": _iso(t + timedelta(seconds=20 * (i + 1))),
                   "HFR": 4.0, "Position": 5000 + 10 * i})
    ev.append({"Event": "AUTOFOCUS-FINISHED" if ok else "AUTOFOCUS-FAILED",
               "Time": _iso(t + timedelta(minutes=3))})
    return ev


class ProbeIO(FakeIO):
    """PS-314: the probe's AF is read from NINA #1's event history."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.nina_events = []

    def af(self, hm, ok=True, points=6):
        self.nina_events += af_events(hm, ok, points)

    async def nina1_events(self, cfg):
        self.calls.append("events")
        return list(self.nina_events)

    async def nina1_autofocus(self, cfg):   # the probe never uses it now
        self.calls.append("direct_af")
        return False, "not used"


def _tick(cfg, armer, io, hm):
    async def run():
        r = await npil.tick(cfg, armer, io, now=T(hm))
        for _ in range(3):
            await asyncio.sleep(0)
        return r
    return asyncio.run(run())


def _events(cfg, step=None):
    return [r for r in read_jsonl(events_path(cfg, NIGHT))
            if r.get("value") == "probe" and (step is None or r.get("step") == step)]


def _world(tmp_path, **kw):
    cfg = cfg_(tmp_path, **kw)
    armer, io = FakeArmer(), ProbeIO(cfg)
    proj = io.store().add_from_target(HEART, budget_hours=5.0)
    io.store().update(proj.id, exposure_overrides={"Ha": 120.0})
    return cfg, armer, io, proj


def _rc(cfg, start, n, exp, ecc, hfr=4.0, filt="Ha", **kw):
    return _run(cfg, start, n, exp, rig="rc16", filt=filt, ecc=ecc, hfr=hfr, **kw)


def _started_af(cfg, armer, io, start="03:08", af="03:10"):
    """Trigger at `start` (3 subs at 120 s, ecc 0.70), NINA's AF at `af`,
    one tick after it: the probe is in its base phase."""
    _rc(cfg, "03:00", 3, 120, 0.70)
    _tick(cfg, armer, io, start)
    io.af(af)
    _tick(cfg, armer, io, (T(af) + timedelta(minutes=4)).strftime("%H:%M"))


# ------------------------------------------------------------- pure logic

def test_trigger_band_and_blocks(tmp_path):
    cfg = cfg_(tmp_path)
    ok = _rc(cfg, "03:00", 3, 120, 0.70)
    t = ep.trigger(cfg, ok)
    assert t["start"] and t["base_s"] == 120 and t["double_s"] == 240
    assert t["pre_ecc"] == 0.70 and "gate 0.65" in t["why"]
    assert not ep.trigger(cfg, _rc(cfg, "04:00", 3, 120, 0.55, write=False))["start"]
    assert not ep.trigger(cfg, _rc(cfg, "04:00", 3, 120, 0.85, write=False))["start"]
    few = _rc(cfg, "05:00", 3, 120, 0.70, stars=10, write=False)
    assert "stars" in ep.trigger(cfg, few)["why"]
    mixed = ok[:2] + _rc(cfg, "06:00", 1, 180, 0.70, write=False)
    assert "mix" in ep.trigger(cfg, mixed)["why"]
    assert "too few" in ep.trigger(cfg, ok[:2])["why"]


def test_double_length_caps(tmp_path):
    # PS-314: the unguided cap no longer limits the probe's 2x subs
    cfg = cfg_(tmp_path, unguided_max_exposure_s=60.0)
    assert ep.double_length(cfg, 60)[0] == 120
    assert ep.double_length(cfg, 300)[0] == 600
    assert ep.double_length(cfg, 300, guided=True)[0] == 600
    assert ep.double_length(cfg, 600)[0] is None       # probe max 900: 1.5x
    cfg = cfg_(tmp_path, night_pilot_probe_max_s=400.0)
    assert ep.double_length(cfg, 300, guided=True)[0] is None
    assert ep.double_length(cfg, 200)[0] == 400


def test_shot_lengths_apply_the_unguided_cap(tmp_path):
    cfg = cfg_(tmp_path, unguided_max_exposure_s=60.0)
    goal = {"Ha": 240.0, "OIII": 600.0, "L": 45.0}
    assert ep.shot_lengths(cfg, goal) == {"Ha": 60.0, "OIII": 60.0, "L": 45.0}
    assert ep.shot_lengths(cfg, goal, guided=True) == goal
    assert ep.double_lengths(cfg, ep.shot_lengths(cfg, goal))[0] == {
        "Ha": 120.0, "OIII": 120.0, "L": 90.0}
    assert ep.shot_lengths(cfg_(tmp_path, unguided_max_exposure_s=0.0), goal) == goal


def test_verdict_from_trail_ratio():
    base = {"n": 2, "trail_px": 2.0}
    assert ep.verdict(base, {"n": 2, "trail_px": 3.0}) == {"verdict": "tracking", "ratio": 1.5}
    assert ep.verdict(base, {"n": 2, "trail_px": 2.2})["verdict"] == "not_tracking"
    assert ep.verdict(base, {"n": 0, "trail_px": None})["verdict"] == "incomplete"


def test_modes_capped_by_pilot(tmp_path):
    assert ep.mode(cfg_(tmp_path)) == "act"
    assert ep.mode(cfg_(tmp_path, night_pilot_mode="advise")) == "advise"
    assert ep.mode(cfg_(tmp_path, night_pilot_probe_mode="off")) == "off"
    assert ep.mode(cfg_(tmp_path, night_pilot_mode="off")) == "off"


# ------------------------------------------------------------- the night

def test_tracking_probe_end_to_end(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    _rc(cfg, "03:00", 3, 120, 0.70)
    _tick(cfg, armer, io, "03:08")
    st = npil.load_state(cfg, NIGHT)
    r = st["probe"]["runs"][0]
    # PS-314: the AF is a restart with the start AF forced, no direct AF
    assert r["phase"] == "af" and "direct_af" not in io.calls
    assert armer.calls == [("restart", "after_exposure")]
    assert reentry.forced_af(cfg, T("03:08")) is not None
    assert [p for p in io.pushes if "probe started" in p["msg"]]
    # no AF in NINA's history yet: still waiting
    _tick(cfg, armer, io, "03:09")
    assert npil.load_state(cfg, NIGHT)["probe"]["runs"][0]["phase"] == "af"
    # NINA #1's AF 03:10 to 03:13: the base phase counts from its end
    io.af("03:10")
    _tick(cfg, armer, io, "03:14")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["phase"] == "base" and r["af"]["ok"]
    assert r["phase_t"] == "2026-10-13T03:13:00Z"
    assert reentry.forced_af(cfg, T("03:14")) is None
    # still 0.70 after the AF: not focus, go to 240 s
    _rc(cfg, "03:14", 2, 120, 0.70)
    _tick(cfg, armer, io, "03:20")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["phase"] == "double" and r["base"]["n"] == 2
    assert io.store().projects[proj.id].exposure_overrides["Ha"] == 240.0
    assert len(armer.calls) == 2
    # trail grows at 240 s (ecc and HFR up): tracking; length goes back
    _rc(cfg, "03:24", 2, 240, 0.85, hfr=5.0)
    _tick(cfg, armer, io, "03:35")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["verdict"] == "tracking" and r["ratio"] >= 1.3
    assert r["phase"] == "done"
    assert io.store().projects[proj.id].exposure_overrides["Ha"] == 120.0
    assert len(armer.calls) == 3
    hist = ep.history(cfg)
    assert len(hist) == 1 and hist[0]["verdict"] == "tracking"
    res = [p for p in io.pushes if "tracking: the stretch grew" in p["msg"]]
    assert len(res) == 1 and res[0]["kind"] == "story"
    assert _events(cfg, "result")
    # once per night: a fresh bad window does not start a second probe
    _rc(cfg, "03:45", 3, 120, 0.70)
    _tick(cfg, armer, io, "03:55")
    assert len(npil.load_state(cfg, NIGHT)["probe"]["runs"]) == 1
    lines = npil.morning_lines(cfg, NIGHT)
    assert any("RC16 elongation probe on Heart Nebula Ha: tracking" in x for x in lines)


def test_not_tracking_when_the_stretch_stays(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    _started_af(cfg, armer, io)
    _rc(cfg, "03:14", 2, 120, 0.70)
    _tick(cfg, armer, io, "03:20")
    _rc(cfg, "03:24", 2, 240, 0.71)
    _tick(cfg, armer, io, "03:35")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["verdict"] == "not_tracking" and r["ratio"] < 1.3
    assert "optics, wind or seeing" in r["text"]


def test_focus_fix_stops_before_doubling(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    _started_af(cfg, armer, io)
    _rc(cfg, "03:14", 2, 120, 0.50)
    _tick(cfg, armer, io, "03:20")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["verdict"] == "focus" and r["phase"] == "done"
    assert armer.calls == [("restart", "after_exposure")]   # the AF only
    assert io.store().projects[proj.id].exposure_overrides["Ha"] == 120.0


def test_failed_af_never_claims_focus(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    _rc(cfg, "03:00", 3, 120, 0.70)
    _tick(cfg, armer, io, "03:08")
    io.af("03:10", ok=False)
    _tick(cfg, armer, io, "03:14")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["phase"] == "base" and not r["af"]["ok"]
    assert "failed" in r["af"]["detail"]
    assert reentry.forced_af(cfg, T("03:14")) is None
    _rc(cfg, "03:14", 2, 120, 0.50)
    _tick(cfg, armer, io, "03:20")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["phase"] == "double" and not r["af"]["ok"]


def test_no_af_goes_on_after_the_wait(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    _rc(cfg, "03:00", 3, 120, 0.70)
    _tick(cfg, armer, io, "03:08")
    _tick(cfg, armer, io, "03:35")     # under 2 + 30 min: still waiting
    assert npil.load_state(cfg, NIGHT)["probe"]["runs"][0]["phase"] == "af"
    _tick(cfg, armer, io, "03:41")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["phase"] == "base" and not r["af"]["ok"]
    assert "no autofocus finished" in r["af"]["detail"]


def test_af_already_running_in_nina_counts(tmp_path):
    """12-14: NINA #1 was in its own block-start AF ("runs 'Run
    Autofocus'"): that AF answers, no restart."""
    cfg, armer, io, proj = _world(tmp_path)
    io.running = ["Heart Nebula", "Heart Nebula filter block", "Run Autofocus"]
    io.af("03:06")                      # started before the probe
    _rc(cfg, "03:00", 3, 120, 0.70)
    _tick(cfg, armer, io, "03:08")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert armer.calls == [] and reentry.forced_af(cfg, T("03:08")) is None
    _tick(cfg, armer, io, "03:10")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["phase"] == "base" and r["af"]["ok"]


def test_refused_restart_for_af_goes_on(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    armer.restart_result = {"ok": False, "detail": "busy"}
    _rc(cfg, "03:00", 3, 120, 0.70)
    _tick(cfg, armer, io, "03:08")
    _tick(cfg, armer, io, "03:09")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["phase"] == "base" and not r["af"]["ok"]
    assert "no restart" in r["af"]["detail"]


def test_base_timeout_is_incomplete(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    _started_af(cfg, armer, io)
    _tick(cfg, armer, io, "03:50")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["verdict"] == "incomplete" and "no 2 subs" in r["why_incomplete"]
    assert ep.history(cfg)[0]["verdict"] == "incomplete"


def test_double_timeout_restores_the_length(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    _started_af(cfg, armer, io)
    _rc(cfg, "03:14", 2, 120, 0.70)
    _tick(cfg, armer, io, "03:20")
    _tick(cfg, armer, io, "05:00")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["verdict"] == "incomplete"
    assert io.store().projects[proj.id].exposure_overrides["Ha"] == 120.0
    assert len(armer.calls) == 3


def test_base_takes_the_filter_the_sequence_moved_to(tmp_path):
    """12-10: the probe started on G 120 s as the sequence moved to its
    L 180 s block; the base phase takes any one filter of the target."""
    cfg, armer, io, proj = _world(tmp_path)
    io.store().update(proj.id, exposure_overrides={"Ha": 120.0, "OIII": 180.0})
    _started_af(cfg, armer, io)
    _rc(cfg, "03:14", 2, 180, 0.70, filt="OIII")
    _tick(cfg, armer, io, "03:22")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["phase"] == "double" and r["base_filter"] == "OIII"
    assert r["base_s"] == 180 and r["double_s"] == 360
    ov = io.store().projects[proj.id].exposure_overrides
    assert ov["Ha"] == 240.0 and ov["OIII"] == 360.0
    _rc(cfg, "03:26", 2, 360, 0.72, filt="OIII")
    _tick(cfg, armer, io, "03:40")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["verdict"] == "not_tracking" and r["double_filter"] == "OIII"
    ov = io.store().projects[proj.id].exposure_overrides
    assert ov == {"Ha": 120.0, "OIII": 180.0}


def test_double_doubles_every_filter(tmp_path):
    """12-09: only OIII went to 480 s and the re-plan shot Ha 240 s for an
    hour. Every filter goes to 2x; the base filter is waited for first,
    then another filter's 2x subs count."""
    cfg, armer, io, proj = _world(tmp_path)
    io.store().update(proj.id, exposure_overrides={"Ha": 120.0, "OIII": 120.0,
                                                   "SII": 120.0})
    _started_af(cfg, armer, io)
    _rc(cfg, "03:14", 2, 120, 0.70)
    _tick(cfg, armer, io, "03:20")
    ov = io.store().projects[proj.id].exposure_overrides
    assert ov == {"Ha": 240.0, "OIII": 240.0, "SII": 240.0}
    # the re-plan shoots OIII first: give Ha its turn for a while
    _rc(cfg, "03:21", 2, 240, 0.80, hfr=5.0, filt="OIII")
    _tick(cfg, armer, io, "03:40")     # the Ha wait: 24 min from 03:20
    assert npil.load_state(cfg, NIGHT)["probe"]["runs"][0]["phase"] == "double"
    _tick(cfg, armer, io, "03:46")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["verdict"] == "tracking" and r["double_filter"] == "OIII"
    assert "Ha base vs OIII 2x subs" in r["text"]
    assert io.store().projects[proj.id].exposure_overrides["OIII"] == 120.0


def test_double_prefers_the_base_filter(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    io.store().update(proj.id, exposure_overrides={"Ha": 120.0, "OIII": 120.0})
    _started_af(cfg, armer, io)
    _rc(cfg, "03:14", 2, 120, 0.70)
    _tick(cfg, armer, io, "03:20")
    _rc(cfg, "03:21", 2, 240, 0.70, filt="OIII")
    _rc(cfg, "03:30", 2, 240, 0.71)
    _tick(cfg, armer, io, "03:40")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["double_filter"] == "Ha" and r["verdict"] == "not_tracking"


def test_short_plan_window_holds_the_start(tmp_path):
    """12-13 / 12-14: the plan moved on to M33 after one 480 s sub. The
    probe starts only where the whole probe fits."""
    cfg, armer, io, proj = _world(tmp_path)
    armer.plan = {"night_of": NIGHT, "targets": [
        {"name": "Heart Nebula", "window_start_utc": "2026-10-13T02:00:00Z",
         "window_end_utc": "2026-10-13T03:30:00Z"},
        {"name": "M33", "window_start_utc": "2026-10-13T03:30:00Z",
         "window_end_utc": "2026-10-13T06:00:00Z"}]}
    _rc(cfg, "03:00", 3, 120, 0.70)
    _tick(cfg, armer, io, "03:08")
    st = npil.load_state(cfg, NIGHT)
    assert not [r for r in st.get("probe", {}).get("runs", []) if r.get("kind") == "act"]
    assert armer.calls == []
    held = _events(cfg, "held")
    assert held and "min left on Heart Nebula" in held[0]["detail"]
    # a long window: it starts
    armer.plan["targets"][0]["window_end_utc"] = "2026-10-13T05:00:00Z"
    _tick(cfg, armer, io, "03:09")
    st = npil.load_state(cfg, NIGHT)
    assert [r for r in st["probe"]["runs"] if r.get("kind") == "act"]


def test_advise_records_and_sends_nothing(tmp_path):
    cfg, armer, io, proj = _world(tmp_path, night_pilot_probe_mode="advise")
    _rc(cfg, "03:00", 3, 120, 0.70)
    _tick(cfg, armer, io, "03:08")
    _tick(cfg, armer, io, "03:09")
    st = npil.load_state(cfg, NIGHT)
    assert st["probe"]["runs"][0]["kind"] == "advise"
    assert armer.calls == [] and reentry.forced_af(cfg, T("03:09")) is None
    assert len(_events(cfg, "would")) == 1


def test_held_by_live_guard(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    armer.state = "PAUSED_OPERATOR"
    _rc(cfg, "03:00", 3, 120, 0.70)
    _tick(cfg, armer, io, "03:08")
    st = npil.load_state(cfg, NIGHT)
    assert not [r for r in st.get("probe", {}).get("runs", []) if r.get("kind") == "act"]
    assert armer.calls == []


def test_active_probe_holds_the_ladder_and_shorten(tmp_path):
    cfg, armer, io, proj = _world(tmp_path, night_pilot_ladder_mode="act")
    st = npil.load_state(cfg, NIGHT)
    st["probe"] = {"runs": [{"id": "p1", "kind": "act", "phase": "base"}]}
    ctx = {"subs": [], "piggy": False}
    out = asyncio.run(npil.ladder(cfg, armer, io, st, ctx, T("03:00")))
    assert out == []
    assert npil.probe_active(st)["id"] == "p1"


def test_status_lists_probe(tmp_path):
    cfg, armer, io, proj = _world(tmp_path)
    _rc(cfg, "03:00", 3, 120, 0.70)
    _tick(cfg, armer, io, "03:08")
    s = npil.status(cfg, NIGHT)
    assert s["probe"]["mode"] == "act" and s["probe"]["runs"][0]["phase"] == "af"


def test_tally_line(tmp_path):
    rows = [{"verdict": "not_tracking"}, {"verdict": "not_tracking"},
            {"verdict": "tracking"}, {"verdict": "incomplete"}]
    t = ep.tally(rows)
    assert t["finished"] == 3 and "not tracking (2 of 3)" in t["line"]
    assert ep.tally([])["line"].startswith("no finished")


def test_config_fields_and_endpoint(tmp_path, monkeypatch):
    from photonscript.scheduler import app as app_mod
    from photonscript.scheduler.routers import night_pilot as rnp
    envs = {f[1] for f in app_mod._CONFIG_FIELDS}
    for k in ("PS_NIGHT_PILOT_PROBE_MODE", "PS_NIGHT_PILOT_PROBE_ECC_HI",
              "PS_NIGHT_PILOT_PROBE_WINDOW", "PS_NIGHT_PILOT_PROBE_SUBS",
              "PS_NIGHT_PILOT_PROBE_MAX_S", "PS_NIGHT_PILOT_PROBE_PER_NIGHT"):
        assert k in envs
    cfg = cfg_(tmp_path)
    ep.append(cfg, {"night": NIGHT, "verdict": "not_tracking"})
    monkeypatch.setattr(app_mod, "get_config", lambda: cfg)
    out = rnp.api_night_probe()
    assert out["mode"] == "act" and out["tally"]["finished"] == 1


def test_ascii_only():
    for p in ("photonscript/scheduler/elong_probe.py",
              "tests/test_scheduler/test_elong_probe.py"):
        Path(p).read_text(encoding="ascii")


def test_filter_cycle_still_triggers(tmp_path):
    cfg = cfg_(tmp_path)
    rows = [_sub(cfg, "03:00", exp=120, rig="rc16", filt="L", ecc=0.70, write=False),
            _sub(cfg, "03:03", exp=120, rig="rc16", filt="R", ecc=0.69, write=False),
            _sub(cfg, "03:06", exp=120, rig="rc16", filt="G", ecc=0.71, write=False)]
    t = ep.trigger(cfg, rows)
    assert t["start"] and t["filters"] == ["G", "L", "R"] and t["filter"] == "G/L/R"
    assert len(ep.phase_rows(rows, None, t["filters"], 120)) == 3
    assert len(ep.phase_rows(rows, None, "G/L/R", 120)) == 3


# ------------------------------------------------------------- PS-314 pure

def test_af_result_from_event_history():
    t0 = T("03:08")
    assert ep.af_result([], t0) is None
    assert ep.af_result(None, t0) is None
    # an AF that ended before the probe asked does not count
    assert ep.af_result(af_events("03:00"), t0) is None
    # one that started a little before and ended after counts
    r = ep.af_result(af_events("03:06"), t0, now=T("03:20"))
    assert r["state"] == "ok" and r["end"] == T("03:09")
    assert ep.af_result(af_events("03:10", ok=False), t0, now=T("03:20"))["state"] == "bad"
    # a failed one, then a good one: the good one answers
    ev = af_events("03:10", ok=False) + af_events("03:15")
    assert ep.af_result(ev, t0, now=T("03:20"))["state"] == "ok"
    # still running: open
    assert ep.af_result(af_events("03:10")[:-1], t0, now=T("03:12"))["state"] == "open"


def test_window_left_and_needs():
    plan = {"targets": [{"name": "Elephant Trunk vdB 142",
                         "window_start_utc": "2026-10-13T02:00:00Z",
                         "window_end_utc": "2026-10-13T02:30:00Z"},
                        {"name": "Elephant Trunk vdB 142",
                         "window_start_utc": "2026-10-13T04:00:00Z",
                         "window_end_utc": "2026-10-13T05:00:00Z"}]}
    assert ep.window_left_min(plan, "Elephant Trunk vdB 142", T("02:02")) == 28.0
    assert ep.window_left_min(plan, "elephant trunk vdb142", T("04:30")) == 30.0
    assert ep.window_left_min(plan, "Elephant Trunk vdB 142", T("03:00")) is None
    assert ep.window_left_min({}, "x", T("03:00")) is None
    assert ep.window_left_min(None, "x", T("03:00")) is None


def test_need_min_covers_the_12_13_case(tmp_path):
    cfg = cfg_(tmp_path)
    # 240 s base, 480 s 2x: 28 min left on the target was never enough
    assert ep.double_need_min(cfg, 240, 480) > 28
    assert ep.need_min(cfg, 240, 480) > ep.double_need_min(cfg, 240, 480)


def test_double_lengths_per_filter(tmp_path):
    cfg = cfg_(tmp_path)
    to, no = ep.double_lengths(cfg, {"Ha": 240.0, "OIII": 240.0, "L": 600.0})
    assert to == {"Ha": 480.0, "OIII": 480.0} and "L" in no


def test_complete_group_prefers_and_orders(tmp_path):
    cfg = cfg_(tmp_path)
    a = _rc(cfg, "03:00", 2, 120, 0.7, filt="OIII", write=False)
    b = _rc(cfg, "03:10", 2, 120, 0.7, filt="Ha", write=False)
    assert ep.complete_group(a + b, 2)[0] == "OIII"
    assert ep.complete_group(a + b, 2, ["Ha"])[0] == "Ha"
    assert ep.complete_group(a[:1] + b[:1], 2) == (None, None, [])


def test_reentry_gate_honors_the_force_once(tmp_path):
    cfg = cfg_(tmp_path, reentry_optimize="af")
    reentry.force_af(cfg, "RC16 elongation probe p1", T("03:00"))
    assert reentry.forced_af(cfg, T("03:30"))["why"] == "RC16 elongation probe p1"
    assert reentry.forced_af(cfg, T("04:01")) is None     # lapsed

    class IO:
        async def get(self, path):
            raise AssertionError("a forced gate reads nothing: " + path)

    async def no_refresh(cfg, io):
        return None
    out = {"verdict": "RUN"}
    orig = reentry.refresh_focuser
    reentry.refresh_focuser = no_refresh
    try:
        asyncio.run(reentry._af_gate(cfg, out, IO(), T("03:10"), "L"))
    finally:
        reentry.refresh_focuser = orig
    assert out["verdict"] == "RUN" and out["forced"] and "forced RUN" in out["why"]
    assert reentry.forced_af(cfg, T("03:10")) is None     # one shot


# ------------------------------------------------- PS-314 unguided cap exempt

def test_cap_unguided_keeps_only_the_probe_sets():
    from photonscript.scheduler.target_planner import cap_unguided
    from photonscript.shared.models import ExposurePlan, FilterType, NinaSequenceTarget

    def plan(f, exp, count=10):
        return ExposurePlan(filter_type=f, exposure_seconds=exp, count=count,
                            acquired=0, gain=200, offset=256)

    def tgt(name):
        return NinaSequenceTarget(name=name, ra_hours=2.55, dec_degrees=61.5,
                                  start_guiding=False,
                                  exposures=[plan(FilterType.HA, 120),
                                             plan(FilterType.OIII, 240)])
    heart, other = tgt("Heart Nebula"), tgt("Soul Nebula")
    ex = {"heartnebula": {"Ha": 120.0, "OIII": 120.0}}
    notes = cap_unguided([heart, other], 60, exempt=ex)
    ha, oiii = heart.exposures
    assert (ha.exposure_seconds, ha.count) == (120, 10)      # the probe's 2x
    assert (oiii.exposure_seconds, oiii.count) == (60, 40)   # not at 2x: capped
    assert [e.exposure_seconds for e in other.exposures] == [60, 60]
    assert any("kept (elongation probe)" in n for n in notes)
    t = tgt("Heart Nebula")
    cap_unguided([t], 60)                                    # no exempt: all capped
    assert [e.exposure_seconds for e in t.exposures] == [60, 60]


def test_unguided_cap_60_probe_shoots_120_and_exempts_only_then(tmp_path):
    """Jeremy 2026-12-19: unguided cap 60 s, the probe exempt: base subs at
    60 s, 2 subs at 120 s, exempt only in the double phase."""
    cfg, armer, io, proj = _world(tmp_path, unguided_max_exposure_s=60.0)
    io.store().update(proj.id, exposure_overrides={"Ha": 240.0})
    _rc(cfg, "03:00", 3, 60, 0.70)
    _tick(cfg, armer, io, "03:05")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["base_s"] == 60 and r["double_s"] == 120
    io.af("03:06")
    _tick(cfg, armer, io, "03:10")
    assert ep.cap_exempt(cfg) == {}
    _rc(cfg, "03:10", 2, 60, 0.70)
    _tick(cfg, armer, io, "03:14")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["phase"] == "double" and r["double_s"] == 120
    ov = io.store().projects[proj.id].exposure_overrides
    assert ov == {"Ha": 120.0, "OIII": 120.0, "SII": 120.0}
    assert ep.cap_exempt(cfg) == {"heartnebula": {"Ha": 120.0, "OIII": 120.0,
                                                  "SII": 120.0}}
    # a service restart mid-phase: the state file says
    ep._EXEMPT = None
    assert ep.cap_exempt(cfg, T("03:15"))["heartnebula"]["Ha"] == 120.0
    _rc(cfg, "03:16", 2, 120, 0.72)
    _tick(cfg, armer, io, "03:25")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["verdict"] == "not_tracking" and r["phase"] == "done"
    assert ep.cap_exempt(cfg) == {}
    ep._EXEMPT = None
    assert ep.cap_exempt(cfg, T("03:26")) == {}
    assert io.store().projects[proj.id].exposure_overrides == {"Ha": 240.0}


def test_exempt_cleared_when_the_double_phase_times_out(tmp_path):
    cfg, armer, io, proj = _world(tmp_path, unguided_max_exposure_s=60.0)
    _rc(cfg, "03:00", 3, 60, 0.70)
    _tick(cfg, armer, io, "03:05")
    io.af("03:06")
    _tick(cfg, armer, io, "03:10")
    _rc(cfg, "03:10", 2, 60, 0.70)
    _tick(cfg, armer, io, "03:14")
    assert ep.cap_exempt(cfg)
    _tick(cfg, armer, io, "05:00")
    r = npil.load_state(cfg, NIGHT)["probe"]["runs"][0]
    assert r["verdict"] == "incomplete" and ep.cap_exempt(cfg) == {}
