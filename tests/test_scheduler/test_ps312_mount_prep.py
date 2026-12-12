"""PS-312: the ProTrack command's mount preparation (afternoon case).

A fake NINA #1 mount (state machine, call log) and a fake TheSky window whose
boxes are greyed until the mount is unparked AND tracking. Pinned: the gates
(nothing is sent when any fails), the order unpark -> track -> wait -> toggle
-> stop tracking -> park, restore on every failure path, a failed restore
shouted, dry run / cancel sending nothing, and that no slew / sync / home is
ever asked for.
"""
import itertools
import json

import pytest

from photonscript.scheduler import mount_prep as mp
from photonscript.scheduler import protrack_ui as pu
from photonscript.shared.config import PhotonScriptConfig

OK_MODEL = {"level": "ok", "line": "OK"}
NO_MODEL = {"level": "block", "line": "no model"}


def _cfg(tmp_path):
    return PhotonScriptConfig(_env_file=None, data_dir=tmp_path / "data",
                              nina_logs_dir=str(tmp_path / "ninalogs"))


class FakeNina:
    def __init__(self, parked=True, tracking=False, dec=89.2, safe=True, slewing=False,
                 connected=True, seq="IDLE", park_works=True, stop_works=True,
                 unpark_works=True):
        self.s = {"AtPark": parked, "TrackingEnabled": tracking, "Declination": dec,
                  "Slewing": slewing, "Connected": connected}
        self.safe, self.seq = safe, seq
        self.calls = []
        self.park_works, self.stop_works, self.unpark_works = park_works, stop_works, unpark_works
        self.hook = None            # called on every info() (to simulate events)

    def info(self):
        if self.hook:
            self.hook(self)
        return dict(self.s)

    def safety(self):
        return {"Connected": True, "IsSafe": self.safe}

    def sequence_state(self):
        return {"State": self.seq}

    def unpark(self):
        self.calls.append("unpark")
        if self.unpark_works:
            self.s["AtPark"] = False

    def park(self):
        self.calls.append("park")
        if self.park_works:
            self.s["AtPark"] = True
            self.s["TrackingEnabled"] = False

    def tracking(self, mode):
        self.calls.append(f"tracking{mode}")
        if mode == 0:
            self.s["TrackingEnabled"] = True
        elif self.stop_works:
            self.s["TrackingEnabled"] = False


class FakeWindow:
    """TheSky's boxes: greyed unless the mount is unparked and tracking."""
    def __init__(self, nina, act="off", adj="off", enable_ever=True):
        self.nina, self.state, self.enable_ever = nina, [act, adj], enable_ever
        self.calls = []

    def _enabled(self):
        return self.enable_ever and not self.nina.s["AtPark"] and self.nina.s["TrackingEnabled"]

    def __call__(self, cfg, action, want):
        self.calls.append((action, want))
        en = self._enabled()
        toggled = []
        if action == "set" and en:
            for i, k in enumerate(("activate", "adjustments")):
                if self.state[i] != want:
                    self.state[i] = want
                    toggled.append(k)
        return json.dumps({"ok": True, "running": True, "windows": ["TPoint"], "toggled": toggled,
                           "note": "", "boxes": [
                               {"key": "activate", "name": "a", "state": self.state[0], "enabled": en},
                               {"key": "adjustments", "name": "b", "state": self.state[1], "enabled": en}]})


def _run(tmp_path, nina, window=None, want=True, armer="DISARMED", **kw):
    window = window or FakeWindow(nina)
    clock = itertools.count()
    steps = []
    kw.setdefault("preflight", OK_MODEL)
    res = mp.toggle_with_prep(
        _cfg(tmp_path), want, nina=nina,
        armer_state=kw.pop("armer_state", lambda: armer), say=steps.append,
        sleep=lambda s: None, mono=lambda: float(next(clock)), runner=window, **kw)
    return res, window, steps


# ---- the happy path -------------------------------------------------------------

def test_afternoon_on_unparks_tracks_toggles_then_restores(tmp_path):
    nina = FakeNina()
    res, win, steps = _run(tmp_path, nina)
    assert res["ok"] and res["protrack"] == "on"
    assert nina.calls == ["unpark", "tracking0", "tracking4", "park"]
    assert res["mount"]["found"]["parked"] is True and res["mount"]["restored"] is True
    assert res["mount"]["now"] == {"parked": True, "tracking": False}
    assert ("set", "on") in win.calls


def test_off_works_the_same_way(tmp_path):
    nina = FakeNina()
    res, win, _ = _run(tmp_path, nina, FakeWindow(nina, "on", "on"), want=False)
    assert res["ok"] and res["protrack"] == "off" and nina.calls[-1] == "park"


def test_unparked_but_not_tracking_only_tracks_and_stops(tmp_path):
    nina = FakeNina(parked=False, tracking=False)
    res, _, _ = _run(tmp_path, nina)
    assert res["ok"] and nina.calls == ["tracking0", "tracking4"]     # never parks what it did not unpark
    assert res["mount"]["restored"] and nina.s["AtPark"] is False


def test_enabled_boxes_never_touch_the_mount(tmp_path):
    nina = FakeNina(parked=False, tracking=True)
    res, _, _ = _run(tmp_path, nina)
    assert res["ok"] and nina.calls == []


def test_already_in_the_state_asked_for_does_nothing(tmp_path):
    nina = FakeNina(parked=False, tracking=True)
    res, win, _ = _run(tmp_path, nina, FakeWindow(nina, "on", "on"))
    assert res["ok"] and nina.calls == [] and ("set", "on") not in win.calls


def test_tracking_and_unparked_but_still_greyed_moves_nothing(tmp_path):
    nina = FakeNina(parked=False, tracking=True)
    res, _, _ = _run(tmp_path, nina, FakeWindow(nina, enable_ever=False))
    assert not res["ok"] and nina.calls == [] and "greys" in res["note"]


# ---- gates: nothing is sent -------------------------------------------------------

@pytest.mark.parametrize("kw,armer,word", [
    ({}, "ARMED", "armer is ARMED"),
    ({}, "RUNNING", "armer is RUNNING"),
    ({}, "", "armer is unknown"),
    ({"seq": "RUNNING"}, "DISARMED", "sequence is running"),
    ({"dec": 41.0}, "DISARMED", "polar park"),
    ({"dec": None}, "DISARMED", "polar park"),
    ({"slewing": True}, "DISARMED", "slewing"),
    ({"safe": False}, "DISARMED", "UNSAFE"),
    ({"connected": False}, "DISARMED", "connected"),
])
def test_gates_refuse_and_send_nothing(tmp_path, kw, armer, word):
    nina = FakeNina(**kw)
    res, win, _ = _run(tmp_path, nina, armer=armer)
    assert res["refused"] and not res["ok"] and word in res["note"]
    assert nina.calls == [] and ("set", "on") not in win.calls


def test_empty_model_refuses_before_any_mount_call(tmp_path):
    nina = FakeNina()
    res, _, _ = _run(tmp_path, nina, preflight=NO_MODEL)
    assert res["refused"] and nina.calls == []


def test_off_during_a_night_refused_before_any_mount_call(tmp_path):
    nina = FakeNina()
    res, _, _ = _run(tmp_path, nina, want=False, armer="RUNNING")
    assert res["refused"] and nina.calls == []


def test_unreadable_nina_refuses(tmp_path):
    class Dead(FakeNina):
        def info(self):
            raise OSError("ninaAPI down")
    res, _, _ = _run(tmp_path, Dead())
    assert not res["ok"] and "could not read NINA" in res["note"]


# ---- dry run / cancel -------------------------------------------------------------

def test_dry_run_prints_the_plan_and_sends_nothing(tmp_path):
    nina = FakeNina()
    res, win, steps = _run(tmp_path, nina, dry_run=True)
    assert res["dry_run"] and nina.calls == [] and ("set", "on") not in win.calls
    assert any("unpark" in s and "start sidereal tracking" in s and "park again" in s for s in steps)


def test_cancel_sends_nothing(tmp_path):
    nina = FakeNina()
    res, _, _ = _run(tmp_path, nina, confirm=lambda text: False)
    assert not res["ok"] and "cancelled" in res["note"] and nina.calls == []


# ---- failures restore ---------------------------------------------------------------

def test_boxes_never_enable_restores_the_mount(tmp_path):
    nina = FakeNina()
    res, _, _ = _run(tmp_path, nina, FakeWindow(nina, enable_ever=False))
    assert not res["ok"] and "greys" in res["note"]
    assert nina.calls == ["unpark", "tracking0", "tracking4", "park"]
    assert res["mount"]["restored"] is True and nina.s["AtPark"] is True


def test_unpark_that_never_happens_still_sends_park(tmp_path):
    nina = FakeNina(unpark_works=False)
    res, _, _ = _run(tmp_path, nina)
    assert not res["ok"] and nina.calls == ["unpark", "park"]


def test_armer_arming_mid_run_aborts_and_restores(tmp_path):
    nina = FakeNina()
    state = {"v": "DISARMED"}
    nina.hook = lambda n: state.update(v="ARMED") if "tracking0" in n.calls else None
    res, win, _ = _run(tmp_path, nina, armer_state=lambda: state["v"])
    assert not res["ok"] and ("set", "on") not in win.calls
    assert nina.calls[-2:] == ["tracking4", "park"]


def test_safety_going_unsafe_mid_run_aborts_and_restores(tmp_path):
    nina = FakeNina()
    orig = nina.tracking

    def tracking(mode):
        orig(mode)
        if mode == 0:
            nina.safe = False
    nina.tracking = tracking
    res, win, _ = _run(tmp_path, nina)
    assert not res["ok"] and "UNSAFE" in res["note"] and ("set", "on") not in win.calls
    assert nina.calls[-2:] == ["tracking4", "park"]


def test_failed_restore_is_shouted(tmp_path):
    nina = FakeNina(park_works=False)
    res, _, _ = _run(tmp_path, nina)
    assert not res["ok"] and res["note"].startswith("MOUNT NOT RESTORED")
    assert res["mount"]["restored"] is False


def test_failed_stop_tracking_is_shouted_and_still_parks(tmp_path):
    nina = FakeNina(stop_works=False)
    res, _, _ = _run(tmp_path, nina)
    assert nina.calls[-1] == "park"                       # still parks after a failed stop
    assert not res["ok"] and res["note"].startswith("MOUNT NOT RESTORED")
    assert "tracking still reads on" in res["mount"]["restore_note"]


def test_ctrl_c_restores_then_raises(tmp_path):
    nina = FakeNina()
    orig = nina.tracking

    def tracking(mode):
        orig(mode)
        if mode == 0:
            raise KeyboardInterrupt
    nina.tracking = tracking
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, nina)
    assert nina.calls[-2:] == ["tracking4", "park"]


# ---- fences -----------------------------------------------------------------------

def test_module_never_slews_syncs_or_homes():
    import inspect
    full = inspect.getsource(mp)
    src = full.split('"""', 2)[2]                       # code only, not the module docstring
    for bad in ("mount/slew", "mount/sync", "mount/home", "park-position", "slew_to", "sync_to",
                "SetTracking", "sky6", "ccdsoft", "start_sequence", "stop_sequence"):
        assert bad not in src, bad
    assert src.isascii()
    assert "/equipment/mount/unpark" in src and "/equipment/mount/park" in src
    assert "mode=" in src


def test_nina_mount_uses_the_documented_paths(monkeypatch):
    seen = []

    class C:
        def __init__(self, url):
            pass

        async def _get(self, path):
            seen.append(path)
            return {}

        async def close(self):
            pass
    from photonscript.telescope_agent import nina_client
    monkeypatch.setattr(nina_client, "NinaClient", C)
    n = mp.NinaMount("http://x/v2/api")
    n.unpark(); n.park(); n.tracking(0); n.tracking(4)
    assert seen == ["/equipment/mount/unpark", "/equipment/mount/park",
                    "/equipment/mount/tracking?mode=0", "/equipment/mount/tracking?mode=4"]
