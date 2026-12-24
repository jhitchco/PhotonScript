"""PS-324: stop the night and page when TheSky says the mount cannot slew.

Replays 2026-12-22 (LastSlewError became 24002 at 02:13:40Z while RUNNING;
both rigs kept imaging) and 2026-12-23 (the code was already there, NINA
logged a failed slew at 01:14:42Z, nothing fired).
"""
import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from photonscript.scheduler import mount_fault as mf
from photonscript.scheduler import mount_ledger as ml
from photonscript.scheduler import prearm as pa
from photonscript.shared.config import PhotonScriptConfig
from photonscript.shared.night_events import events_path
from photonscript.shared.phd2_store import night_of, read_jsonl

ROOT = Path(__file__).resolve().parents[2]
T22 = datetime(2026, 12, 23, 2, 13, 40)
T23 = datetime(2026, 12, 24, 1, 14, 50)
SLEW_ERR = {"t": "2026-12-24T01:14:42Z", "level": "ERROR",
            "line": "2026-12-23T18:14:42.2368|ERROR|AscomTelescope.cs|SlewToCoordinates|579"}


def _cfg(tmp_path, **kw):
    return PhotonScriptConfig(_env_file=None, data_dir=str(tmp_path / "data"),
                              thesky_user_dir=str(tmp_path / "thesky"), **kw)


def _truth(code=0.0, **kw):
    return {"connected": True, "parked": False, "tracking": True, "slew_complete": True,
            "last_slew_error": code, "ra_h": 23.35, "dec_d": 61.2, "az": 10.0, "alt": 30.0,
            **kw}


class _Armer:
    def __init__(self, state="RUNNING", ok=True):
        self.state, self.ok, self.pauses = state, ok, []

    async def pause(self, **kw):
        self.pauses.append(kw)
        if self.ok:
            self.state = "PAUSED_OPERATOR"
        return {"ok": self.ok, "detail": "armer said no"}


def _env(tmp_path, armer, **cfgkw):
    """step(now, code, nina) = one ledger tick plus the fault check."""
    cfg, led, st, pushes = _cfg(tmp_path, **cfgkw), {}, {}, []

    async def notify(c, msg, **kw):
        pushes.append((msg, kw))

    async def _step(now, code, nina):
        res = await ml.tick(cfg, armer.state, now, read=lambda c: _truth(code),
                            nina_scan=lambda c, n, s: ([], list(nina), None),
                            notify=notify, state=led)
        return await mf.check(cfg, armer, res, now, notify=notify, state=st)
    return cfg, pushes, (lambda now, code, nina=(): asyncio.run(_step(now, code, nina)))


def test_dec22_new_fault_stops_both_rigs_and_pages_once(tmp_path):
    a = _Armer()
    cfg, pushes, step = _env(tmp_path, a)
    assert step(T22 - timedelta(seconds=15), 0.0)["state"] == "ok"
    out = step(T22, 24002.0)
    assert out["state"] == "stop" and out["why"] == "new"
    assert a.pauses[0]["piggy"] == "pause" and a.pauses[0]["when"] == "now"
    assert "24002" in a.pauses[0]["by"]
    for i in range(1, 20):
        step(T22 + timedelta(seconds=15 * i), 24002.0)
    assert len(a.pauses) == 1 and len(pushes) == 1      # no bare-code ledger push either
    msg, kw = pushes[0]
    assert kw["priority"] == 1 and kw["kind"] == "act" and kw["safety"] is True
    assert "cannot slew" in msg and "Reboot Normally" in msg and "Resume" in msg
    ev = [r for r in read_jsonl(events_path(cfg, night_of(cfg, T22))) if r["kind"] == mf.KIND]
    assert [e["value"] for e in ev] == ["stop"] and ev[0]["code"] == 24002
    assert list(ml.incidents_dir(cfg).glob("*slew_error.json"))   # still frozen


def test_dec23_leftover_code_stops_on_the_next_failed_nina_slew(tmp_path):
    a = _Armer()
    _c, pushes, step = _env(tmp_path, a)
    for i in range(4, 0, -1):                            # the code alone: nothing
        assert step(T23 - timedelta(minutes=i), 24002.0)["state"] == "fault"
    assert not a.pauses and not pushes
    out = step(T23, 24002.0, [SLEW_ERR])
    assert out["state"] == "stop" and out["why"] == "nina"
    assert len(a.pauses) == 1 and "NINA's slew just failed" in pushes[0][0]


def test_resume_on_a_still_dead_mount_stops_again(tmp_path):
    a = _Armer()
    _c, pushes, step = _env(tmp_path, a)
    step(T23, 24002.0, [SLEW_ERR])
    a.state = "RUNNING"                                  # Resume, not yet slewed
    assert step(T23 + timedelta(minutes=2), 24002.0)["state"] == "fault"
    again = {**SLEW_ERR, "t": "2026-12-24T01:24:59Z"}
    assert step(T23 + timedelta(minutes=10), 24002.0, [again])["state"] == "stop"
    assert len(a.pauses) == 2 and len(pushes) == 2


@pytest.mark.parametrize("nina", [
    [{**SLEW_ERR, "t": "2026-12-23T20:00:00Z"}],         # history read after a restart
    [{**SLEW_ERR, "line": "2026-12-23T18:36:59.1|ERROR|SequenceTrigger.cs|Run|132|Failed: "
                          "Trigger: AutofocusAfterTimeTrigger"}],
])
def test_old_or_unrelated_nina_errors_do_not_stop(tmp_path, nina):
    a = _Armer()
    _c, pushes, step = _env(tmp_path, a)
    assert step(T23, 24002.0, nina)["state"] == "fault"
    assert not a.pauses and not pushes


def test_a_failed_nina_slew_without_the_fault_code_does_not_stop(tmp_path):
    a = _Armer()
    _c, pushes, step = _env(tmp_path, a)
    assert step(T23, 0.0, [SLEW_ERR])["state"] == "ok"
    assert not a.pauses and not pushes


def test_other_slew_errors_keep_the_plain_ledger_push(tmp_path):
    a = _Armer()
    _c, pushes, step = _env(tmp_path, a)
    step(T22 - timedelta(seconds=15), 0.0)
    assert step(T22, 228.0)["state"] == "ok"             # FindHome not supported
    assert not a.pauses
    assert len(pushes) == 1 and pushes[0][1]["priority"] == 0 and "228" in pushes[0][0]


def test_armed_pages_then_stops_if_the_night_starts_soon(tmp_path):
    a = _Armer("ARMED")
    _c, pushes, step = _env(tmp_path, a)
    assert step(T23, 24002.0, [SLEW_ERR])["state"] == "alert"
    assert not a.pauses and len(pushes) == 1
    a.state = "RUNNING"
    assert step(T23 + timedelta(minutes=3), 24002.0)["state"] == "stop"
    assert len(a.pauses) == 1


def test_armed_pause_expires_and_clears_with_the_code(tmp_path):
    a = _Armer("ARMED")
    _c, _p, step = _env(tmp_path, a)
    step(T23, 24002.0, [SLEW_ERR])
    a.state = "RUNNING"
    assert step(T23 + timedelta(minutes=30), 24002.0)["state"] == "fault"
    a.state = "ARMED"
    step(T23 + timedelta(minutes=61), 24002.0,
         [{**SLEW_ERR, "t": "2026-12-24T02:15:00Z"}])
    step(T23 + timedelta(minutes=62), 0.0)               # rebooted
    a.state = "RUNNING"
    assert step(T23 + timedelta(minutes=63), 0.0)["state"] == "ok"
    assert not a.pauses


@pytest.mark.parametrize("state", ["WATCHING", "PAUSED_UNSAFE", "COMPLETE", "DISARMED"])
def test_not_running_pages_at_most_hourly_and_never_pauses(tmp_path, state):
    a = _Armer(state)
    _c, pushes, step = _env(tmp_path, a)
    for i in range(6):
        t = T23 + timedelta(minutes=9 * i)
        step(t, 24002.0, [{**SLEW_ERR, "t": t.isoformat() + "Z"}])
    assert not a.pauses and len(pushes) == 1


def test_a_failed_stop_says_so(tmp_path):
    a = _Armer(ok=False)
    _c, pushes, step = _env(tmp_path, a)
    assert step(T23, 24002.0, [SLEW_ERR])["state"] == "stop_failed"
    assert "stop FAILED" in pushes[0][0] and "Make Safe" in pushes[0][0]


def test_modes(tmp_path):
    assert _cfg(tmp_path).mount_fault_mode == "stop"
    a = _Armer()
    _c, pushes, step = _env(tmp_path / "a", a, mount_fault_mode="alert")
    assert step(T23, 24002.0, [SLEW_ERR])["state"] == "alert"
    assert not a.pauses and "Nothing was stopped" in pushes[0][0]
    _c, pushes, step = _env(tmp_path / "b", a, mount_fault_mode="off")
    step(T22 - timedelta(seconds=15), 0.0)
    assert step(T22, 24002.0)["state"] == "off"
    assert not a.pauses and len(pushes) == 1             # the PS-252 push is back
    # TheSky not answering is not "fixed"
    assert asyncio.run(mf.check(_cfg(tmp_path), a, {"thesky": None}))["state"] == "unknown"


def test_the_loop_hands_each_read_to_the_check(tmp_path, monkeypatch):
    a, seen = _Armer(), []

    async def tick(cfg, state, *_a, **_k):
        return {"state": "ok", "thesky": _truth(24002.0)}

    async def check(cfg, armer, res):
        seen.append((armer, res["thesky"]["last_slew_error"]))

    async def stop(_s):
        raise asyncio.CancelledError
    monkeypatch.setattr(ml, "tick", tick)
    monkeypatch.setattr(mf, "check", check)
    monkeypatch.setattr(ml.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ml.run_mount_ledger(lambda: _cfg(tmp_path), lambda: a))
    assert seen == [(a, 24002.0)]


def test_prearm_fails_while_the_fault_is_there():
    bad = [r for r in pa.mount_rows(_truth(24002.0), None) if r["label"] == "Mount can slew"]
    assert bad and bad[0]["status"] == "fail" and "Reboot Normally" in bad[0]["fix"]
    assert not [r for r in pa.mount_rows(_truth(228.0), None) if r["label"] == "Mount can slew"]


def test_never_moves_the_mount_and_is_on_the_system_page():
    src = (ROOT / "photonscript/scheduler/mount_fault.py").read_text(encoding="utf-8")
    for bad in ("mount_park", "mount_slew", "FindHome(", ".Park(", "SetTracking", "TheSkyClient"):
        assert bad not in src
    app = (ROOT / "photonscript/scheduler/app.py").read_text(encoding="utf-8")
    assert '("mount_fault_mode", "PS_MOUNT_FAULT_MODE"' in app


@pytest.mark.parametrize("rel", ["photonscript/scheduler/mount_fault.py",
                                 "tests/test_scheduler/test_ps324_mount_fault.py"])
def test_ascii(rel):
    assert (ROOT / rel).read_text(encoding="utf-8").isascii()
