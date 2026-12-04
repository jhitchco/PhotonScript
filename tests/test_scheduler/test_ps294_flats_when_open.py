"""PS-294: flats whenever the roof is open (Jeremy, 2026-12-04).

2026-12-02 and 12-03 were roof-closed nights. Two gaps kept the RC16 from
any flats:

  * dawn: the night ended paused, the RC16 End area reached its dawn flat
    block under a closed roof and skipped it (SafetyMonitorCondition), and
    the armer ran its paused-at-dawn shutdown at astro dawn + 30 (06:04),
    16 min before the first RC16 flat window (06:20). A roof that opened at
    dawn would still have given no RC16 flats.
  * dusk: the dusk flats reshoot only "stale" filters (45 d, an optics
    change, focus moved). The owed report also counts a short newest set
    ("newest set has 8 of 15"), so B / G / R / Ha (40-41 d, 5-12 of 15)
    stayed owed while the dusk flats skipped as "nothing stale", with the
    roof open 16:44-17:21 local around sunset on 12-03.

Pinned here: the dawn block waits for the roof (bounded by the plan's end)
and unparks before its slew; the armer holds the paused-at-dawn shutdown for
the flat window and hands over to RUNNING when the roof opens; a short set
is stale for the reshoots.
"""
from datetime import datetime, timedelta

import pytest

import photonscript.scheduler.armer as armer_mod
from photonscript.scheduler import calibration as cal
from photonscript.scheduler import calibration_owed as co
from photonscript.scheduler.armer import Armer
from photonscript.shared.config import PhotonScriptConfig
from tests.test_scheduler.test_dawn_flats_1024 import (  # noqa: F401 - fixture
    _SlowFlats, _named, sky)
from tests.test_scheduler.test_ps77_safety_stop import (
    TIMES, _gen, _short, _vals, _walk)


# ---- the dawn block waits for the roof -------------------------------------------

def test_dawn_block_waits_for_the_roof_then_unparks(sky):
    seq = _gen(oiii=200, ha=200)
    outer = _named(seq, "DAWN_FLATS_WHEN_ROOF_OPEN")
    wait, flats = _vals(outer, "Items")
    assert wait["Name"].startswith("WAIT_SAFE_FOR_DAWN_FLATS")
    assert [_short(c["$type"]) for c in _vals(wait, "Conditions")] == [
        "LoopWhileUnsafe", "TimeCondition"]
    # the flats keep their closed-roof skip; the outer box has no condition
    assert flats["Name"].startswith("DAWN_SKY_FLATS")
    assert not _vals(outer, "Conditions")
    kinds = [_short(d["$type"]) for d in _vals(flats, "Items")]
    assert kinds[:4] == ["Annotation", "UnparkScope", "SlewScopeToAltAz",
                         "SetTracking"]


def test_dawn_block_without_the_wait_is_the_old_shape(sky, monkeypatch):
    monkeypatch.setenv("PS_DAWN_FLATS_WAIT_FOR_ROOF", "false")
    seq = _gen(oiii=200, ha=200)
    assert not [d for d in _walk(seq)
                if str(d.get("Name") or "").startswith("DAWN_FLATS_WHEN_ROOF_OPEN")]
    flats = _named(seq, "DAWN_SKY_FLATS")
    kinds = [_short(d["$type"]) for d in _vals(flats, "Items")]
    assert kinds[:3] == ["Annotation", "SlewScopeToAltAz", "SetTracking"]


def _first_flat(sky):
    return min(_SlowFlats(_gen(oiii=200, ha=200)).run().flats)


def test_sim_roof_opening_at_dawn_gets_flats(sky):
    """Closed from mid-night until just after the first flat set would have
    started on a clear dawn: the RC16 now waits and shoots flats."""
    first = _first_flat(sky)
    opens = first + 120
    sim = _SlowFlats(_gen(oiii=200, ha=200),
                     unsafe=[(TIMES["DawnProvider"] - 7200, opens)]).run()
    assert sim.flats and min(sim.flats) >= opens


def test_sim_roof_opening_at_dawn_got_none_before(sky, monkeypatch):
    first = _first_flat(sky)
    monkeypatch.setenv("PS_DAWN_FLATS_WAIT_FOR_ROOF", "false")
    sim = _SlowFlats(_gen(oiii=200, ha=200),
                     unsafe=[(TIMES["DawnProvider"] - 7200, first + 120)]).run()
    assert sim.flats == []


def test_sim_closed_all_morning_still_ends_and_parks(sky):
    """The wait is bounded: closed through the whole window, no flat, and the
    End area still reaches its park."""
    nd = TIMES["NauticalDawnProvider"]
    sim = _SlowFlats(_gen(oiii=200, ha=200),
                     unsafe=[(nd - 7200, nd + 4 * 3600)]).run()
    assert sim.flats == []
    assert [t for t in sim.parks if t >= nd]


# ---- the armer holds the paused-at-dawn shutdown -----------------------------------

def _armer(tmp_path, **cfg):
    return Armer(PhotonScriptConfig(data_dir=tmp_path, piggyback_enabled=True,
                                    **cfg))


def _live_plan(dawn_ago_min, naut_ago_min, sunrise_in_min=60):
    now = datetime.utcnow()
    iso = lambda d: d.isoformat() + "Z"  # noqa: E731
    return {"night_of": "x",
            "dawn_utc": iso(now - timedelta(minutes=dawn_ago_min)),
            "naut_dawn_utc": iso(now - timedelta(minutes=naut_ago_min)),
            "sunrise_utc": iso(now + timedelta(minutes=sunrise_in_min))}


def _wire(monkeypatch, a, safe):
    calls = []

    async def _safe():
        return safe

    async def _shutdown(reason="dawn"):
        calls.append(reason)
        return "stop ok"

    async def _notify(cfg, msg, **kw):
        calls.append(("notify", msg))

    async def _story(*a_, **k):
        return None

    monkeypatch.setattr(a, "_is_safe", _safe)
    monkeypatch.setattr(a, "dawn_shutdown", _shutdown)
    monkeypatch.setattr(a, "_story", _story)
    monkeypatch.setattr(armer_mod, "notify", _notify)
    return calls


@pytest.mark.asyncio
async def test_paused_at_dawn_holds_for_the_flat_window(tmp_path, monkeypatch):
    a = _armer(tmp_path)
    a.state = "PAUSED_UNSAFE"
    a.plan = _live_plan(dawn_ago_min=35, naut_ago_min=8)
    calls = _wire(monkeypatch, a, safe=False)
    await a._tick()
    assert calls == []
    assert a.state == "PAUSED_UNSAFE"
    assert a.detail.startswith("Dawn while paused: shutdown held until")


@pytest.mark.asyncio
async def test_roof_opening_at_dawn_hands_over_to_running(tmp_path, monkeypatch):
    a = _armer(tmp_path)
    a.state = "PAUSED_UNSAFE"
    a.plan = _live_plan(dawn_ago_min=35, naut_ago_min=8)
    calls = _wire(monkeypatch, a, safe=True)
    await a._tick()
    assert a.state == "RUNNING"
    assert a.detail.startswith("Roof open at dawn: flats")
    assert calls and calls[0][0] == "notify" and "dawn" not in calls[1:]
    # the next tick is RUNNING's own dawn branch: held while the roof is open
    calls.clear()
    await a._tick()
    assert calls == [] and a.state == "RUNNING"
    assert a.detail.startswith("Dawn flat window: shutdown held until")


@pytest.mark.asyncio
async def test_paused_shuts_down_once_the_window_is_over(tmp_path, monkeypatch):
    a = _armer(tmp_path)
    a.state = "PAUSED_UNSAFE"
    a.plan = _live_plan(dawn_ago_min=110, naut_ago_min=80, sunrise_in_min=-30)
    calls = _wire(monkeypatch, a, safe=False)
    await a._tick()
    assert calls[0] == "dawn while paused"
    assert a.state == "COMPLETE"


@pytest.mark.asyncio
async def test_no_hold_when_off_or_nina_was_stopped(tmp_path, monkeypatch):
    a = _armer(tmp_path, dawn_flats_wait_for_roof=False)
    a.state = "PAUSED_UNSAFE"
    a.plan = _live_plan(dawn_ago_min=35, naut_ago_min=8)
    calls = _wire(monkeypatch, a, safe=False)
    await a._tick()
    assert calls[0] == "dawn while paused"

    b = _armer(tmp_path / "b")
    b.state = "PAUSED_UNSAFE"
    b.plan = _live_plan(dawn_ago_min=35, naut_ago_min=8)
    b._unsafe_stopped = True
    calls = _wire(monkeypatch, b, safe=False)
    await b._tick()
    assert calls[0] == "dawn while paused"


# ---- dusk / dawn reshoots: a short set is owed ----------------------------------

ALL = ("Ha", "OIII", "SII", "R", "G", "B", "L")


def _health(monkeypatch, by_bucket):
    """Every filter has a fresh full set unless by_bucket says otherwise
    (a missing filter is stale by itself)."""
    bb = {f: {"date": "2026-11-21", "count": 15, "age_days": 13} for f in ALL}
    bb.update(by_bucket)
    monkeypatch.setattr(cal, "calibration_health",
                        lambda c: {"FLAT": {"by_bucket": bb}})
    monkeypatch.setattr(co, "used_filters", lambda c, r="rc16", **k: set())
    monkeypatch.setattr(co, "optics_moved_filters", lambda c, r="rc16", **k: set())


def test_short_set_is_stale_for_the_reshoots(tmp_path, monkeypatch):
    # 2026-12-03 on the scope: B 8, G 6, R 5, Ha 12 of 15 at 40-41 d
    bb = {f: {"date": "2026-10-24", "count": 15, "age_days": 41}
          for f in ("L", "R", "G", "B", "Ha", "OIII")}
    _health(monkeypatch, bb)
    monkeypatch.setattr(co, "short_flat_filters",
                        lambda c, r="rc16": {"B", "G", "R", "Ha"})
    cfg = PhotonScriptConfig(_env_file=None, data_dir=str(tmp_path))
    assert set(cal.stale_flat_filters(cfg)) == {"B", "G", "R", "Ha"}


def test_short_set_rule_can_be_turned_off(tmp_path, monkeypatch):
    bb = {"B": {"date": "2026-10-24", "count": 8, "age_days": 41}}
    _health(monkeypatch, bb)
    monkeypatch.setattr(co, "short_flat_filters", lambda c, r="rc16": {"B"})
    cfg = PhotonScriptConfig(_env_file=None, data_dir=str(tmp_path),
                             calibration_flats_short_owed=False)
    assert cal.stale_flat_filters(cfg) == []


def test_short_flat_filters_counts_the_newest_set(tmp_path, monkeypatch):
    sessions = {"B": {"2026-09-01": 15, "2026-10-24": 8},
                "L": {"2026-10-25": 15},
                "SII": {"2026-11-01": 3, "2026-11-21": 15},
                "R": {"2026-10-24": 0}}   # no count known: not short
    monkeypatch.setattr(co, "_flat_sessions", lambda *a, **k: sessions)
    cfg = PhotonScriptConfig(_env_file=None, data_dir=str(tmp_path))
    assert co.short_flat_filters(cfg, "rc16") == {"B"}


def test_a_broken_short_check_never_blocks_the_flats(tmp_path, monkeypatch):
    bb = {"L": {"date": "2026-08-01", "count": 15, "age_days": 120}}
    _health(monkeypatch, bb)

    def boom(*a, **k):
        raise RuntimeError("no QA store")
    monkeypatch.setattr(co, "short_flat_filters", boom)
    cfg = PhotonScriptConfig(_env_file=None, data_dir=str(tmp_path))
    assert cal.stale_flat_filters(cfg) == ["L"]
