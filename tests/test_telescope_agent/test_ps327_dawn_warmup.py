"""PS-327: NINA's own dawn warm-up is not a cooling stall.

2026-12-29: both sequences ran Warm Camera at 05:48 / 05:49 MST, the plan's
dawn was 05:51, and the cooler watchdog reconnected both cameras mid warm-up
("sensor 2.5 C fell only -2.5 C in 8 min") and cooled them back to 0 C."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from photonscript.shared import cooler_recovery as cr
from tests.test_telescope_agent.test_cooling_watchdog import (
    STALLED, Clock, FakePort, _agent, _agent_feed, _cfg, _feed, _watch)


def _tree(cool="FINISHED", warm="CREATED", values=False, typed=False):
    """The live shape: Start (cool), Targets, End (warm)."""
    def items(*x):
        return {"$values": list(x)} if values else list(x)

    def step(name, status):
        if typed:
            return {"$type": f"NINA.Sequencer.SequenceItem.Camera.{name}, NINA",
                    "Status": status}
        return {"Name": name.replace("Camera", " Camera"), "Status": status}
    return {"Success": True, "Response": [
        {"GlobalTriggers": []},
        {"Name": "Start_Container", "Status": "FINISHED",
         "Items": items(step("CoolCamera", cool))},
        {"Name": "Targets_Container", "Status": "FINISHED",
         "Items": items({"Name": "M33", "Status": "FINISHED",
                         "Items": items(step("CoolCamera", "CREATED"))})},
        {"Name": "End_Container", "Status": "RUNNING",
         "Items": items(step("WarmCamera", warm))}]}


@pytest.mark.parametrize("warm,expect", [
    ("RUNNING", "RUNNING"), ("FINISHED", "FINISHED"), ("FAILED", "FAILED"),
    ("CREATED", None), ("SKIPPED", None)])
@pytest.mark.parametrize("values", [False, True])
@pytest.mark.parametrize("typed", [False, True])
def test_warming_in(warm, expect, values, typed):
    assert cr.warming_in(_tree(warm=warm, values=values, typed=typed)) == expect


def test_a_cool_after_the_warm_means_cold_again():
    tree = [{"Name": "Warm Camera", "Status": "FINISHED"},
            {"Name": "Cool Camera", "Status": "RUNNING"}]
    assert cr.warming_in(tree) is None


@pytest.mark.parametrize("tree", [None, [], {}, "x", [None, 3], {"Response": None}])
def test_warming_in_odd_trees(tree):
    assert cr.warming_in(tree) is None


def _read(monkeypatch, tree, err=None, reads=None):
    import photonscript.scheduler.sideload as side

    async def state(base, client=None):
        if reads is not None:
            reads.append(base)
        if isinstance(err, Exception):
            raise err
        return tree, err
    monkeypatch.setattr(side, "read_sequence_state", state)


def test_unreadable_nina_is_not_warming(monkeypatch):
    _read(monkeypatch, None, "timeout")
    assert asyncio.run(cr.sequence_warming("http://x")) is None
    _read(monkeypatch, None, RuntimeError("down"))
    assert asyncio.run(cr.sequence_warming("http://x")) is None


# ---- the watch -------------------------------------------------------------

def test_watch_leaves_a_warm_up_alone_then_recovers_a_stall(tmp_path):
    cfg = _cfg(tmp_path)
    clock, sent, asked = Clock(), [], []
    port = FakePort(STALLED, after={"CoolerPower": 85.0})
    w = _watch(cfg, port, clock, sent)
    state = {"warm": "RUNNING"}

    async def warming():
        asked.append(clock.t)
        return state["warm"]
    w.warming_fn = warming
    res = _feed(w, clock, STALLED, 30, step_s=5)
    assert {r["action"] for r in res} == {"warming"}
    assert port.calls == [] and sent == []
    assert cr.attempts(cfg, "piggyback", clock.t) == []   # no budget spent
    assert len(asked) <= 4                    # once per 8 min window, not per poll
    state["warm"] = None                      # a real stall is still recovered
    res = _feed(w, clock, STALLED, 9)
    assert [r["action"] for r in res] == ["reconnected"]


# ---- the agent -------------------------------------------------------------

def test_agent_leaves_the_dawn_warm_up_alone(tmp_path, monkeypatch):
    reads = []
    a, sent = _agent(tmp_path, monkeypatch, "PAUSED_UNSAFE")
    _read(monkeypatch, _tree(warm="FINISHED"), reads=reads)
    _agent_feed(a, Clock(), 30)
    assert reads and a.nina.calls == [] and sent == []


def test_agent_still_recovers_a_stall_mid_night(tmp_path, monkeypatch):
    a, _sent = _agent(tmp_path, monkeypatch, "RUNNING")
    _read(monkeypatch, _tree(warm="CREATED"))
    _agent_feed(a, Clock(), 10)
    assert a.nina.calls == ["disconnect", "connect", ("cool", 0.0, 0.0)]


def test_last_nights_sequence_does_not_hide_a_pre_cool_stall(tmp_path, monkeypatch):
    """ARMED = before tonight's dispatch: NINA may still hold last night's."""
    reads = []
    a, _sent = _agent(tmp_path, monkeypatch, "ARMED")
    _read(monkeypatch, _tree(warm="FINISHED"), reads=reads)
    assert asyncio.run(a._sequence_warming()) is None
    assert reads == []


# ---- the armer's cooler nanny ----------------------------------------------

@pytest.mark.parametrize("warm,cooled", [("RUNNING", []), ("CREATED", [0.0])])
def test_nanny_does_not_cool_a_warming_camera(monkeypatch, warm, cooled):
    import photonscript.scheduler.armer as armer_mod
    import photonscript.shared.rigs as rigs_mod
    _read(monkeypatch, _tree(warm=warm))
    cools, notes = [], []

    async def info(base):
        return {"Temperature": 6.0, "CoolerOn": False}

    async def cool(base, temp, minutes=0.0):
        cools.append(temp)
        return {"ok": True}

    async def notify(cfg, msg, **kw):
        notes.append(msg)
    monkeypatch.setattr(rigs_mod, "rig_ids", lambda cfg: ["rc16"])
    monkeypatch.setattr(rigs_mod, "rig_config",
                        lambda cfg, r: SimpleNamespace(nina_base_url="http://x"))
    monkeypatch.setattr(rigs_mod, "rig_setpoint", lambda cfg, r: 0.0)
    monkeypatch.setattr(rigs_mod, "nina_camera_info", info)
    monkeypatch.setattr(rigs_mod, "nina_cool", cool)
    monkeypatch.setattr(armer_mod, "notify", notify)
    a = armer_mod.Armer.__new__(armer_mod.Armer)
    a.config = SimpleNamespace(cooler_nanny=True, cool_lead_minutes=30,
                               cooling_tolerance_c=1.0, cool_ramp_minutes=0.0)
    now = datetime(2026, 12, 29, 12, 48)
    a.plan = {"dusk_utc": "2026-12-29T01:20:00Z", "dawn_utc": "2026-12-29T12:51:00Z"}
    a._dawn = lambda: now + timedelta(minutes=3)
    a._cooler_warm_since = {}
    for k in ("_cooler_alerted", "_cooler_fight_alerted", "_cooler_cmd_alerted",
              "_cooler_stuck_alerted"):
        setattr(a, k, {})
    asyncio.run(a._reconcile_cooler(now))
    assert cools == cooled and bool(notes) == bool(cooled)
