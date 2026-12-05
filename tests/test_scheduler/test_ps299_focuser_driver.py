"""PS-299: the RC16 EAF driver is flaky, not the focuser (Jeremy,
2026-12-05: "it's not the focuser ... the driver is flaky ... you should not
blame it on a hardware fault ... work around it").

Pinned: the re-entry af gate (and the twilight refresh gate) disconnect and
reconnect NINA #1's focuser before the AF; the twilight AF carries that
gate; focuser_reconnect allows up to 3 reconnects a night and the night
pilot uses force() on a focuser verdict instead of "hardware, nothing
sent"; the pages say driver, never USB / hardware.
"""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

from photonscript.scheduler import af_stall
from photonscript.scheduler import focuser_reconnect as fr
from photonscript.scheduler import night_pilot as npl
from photonscript.scheduler import reentry as re_
from photonscript.scheduler.sequence_lint import _exec_items, lint
from photonscript.shared.config import PhotonScriptConfig

NOW = datetime(2026, 12, 5, 5, 55)


def _cfg(tmp_path, **kw):
    kw.setdefault("data_dir", str(tmp_path / "data"))
    return PhotonScriptConfig(_env_file=None, **kw)


class GateIO:
    """re-entry LiveIO stand-in with the focuser reconnect calls."""

    def __init__(self, before=5507, after=5507, connected=True, connect_ok=True):
        self.calls = []
        self.pos = before
        self._after, self._connected, self._ok = after, connected, connect_ok

    async def get(self, path):
        self.calls.append(("get", path))
        if path == "/equipment/focuser/info":
            return {"Position": self.pos, "Temperature": 16.29,
                    "Connected": self._connected if self.pos == self._after else True}
        if path == "/event-history":
            return []
        return {}

    async def disconnect_focuser(self):
        self.calls.append(("disconnect",))
        return {"ok": True}

    async def connect_focuser(self):
        self.calls.append(("connect",))
        self.pos = self._after
        return {"ok": True} if self._ok else None

    async def reports(self):
        return []

    async def move(self, position):
        self.calls.append(("move", position))
        return {}

    async def sleep(self, s):
        self.calls.append(("sleep", s))


def test_refresh_gate_reconnects_and_never_skips(tmp_path):
    cfg = _cfg(tmp_path, reentry_optimize="on")
    io = GateIO()
    out = asyncio.run(re_.run_gate(cfg, "refresh", "twilight", io=io, now=NOW))
    assert out["verdict"] == "RUN"
    names = [c[0] for c in io.calls]
    assert names.index("disconnect") < names.index("connect")
    assert ("sleep", 5.0) in io.calls
    assert out["refresh"]["ok"] and "focuser reconnected" in out["why"]


def test_af_gate_reconnects_first_then_decides(tmp_path):
    cfg = _cfg(tmp_path, reentry_optimize="advise")
    io = GateIO()
    out = asyncio.run(re_.run_gate(cfg, "af", "M33 Core P3", "L", io=io, now=NOW))
    assert out["verdict"] == "RUN"
    names = [c[0] if c[0] != "get" else c[1] for c in io.calls]
    assert names.index("disconnect") < names.index("/event-history")
    assert out["refresh"]["line"].startswith("focuser reconnected")


def test_failed_reconnect_still_runs_the_af(tmp_path):
    cfg = _cfg(tmp_path, reentry_optimize="on")
    io = GateIO(after=None, connect_ok=False)
    out = asyncio.run(re_.run_gate(cfg, "refresh", "twilight", io=io, now=NOW))
    assert out["verdict"] == "RUN" and out["refresh"]["ok"] is False
    assert "the AF runs anyway" in out["why"]


def test_refresh_off_and_old_fakes_do_nothing(tmp_path):
    io = GateIO()
    off = _cfg(tmp_path, reentry_optimize="on", focuser_refresh_before_af=False)
    out = asyncio.run(re_.run_gate(off, "refresh", "twilight", io=io, now=NOW))
    assert out["verdict"] == "RUN" and not any(c[0] == "disconnect" for c in io.calls)

    class Old:   # an IO without the reconnect calls (older fakes)
        async def get(self, path):
            return None
    assert asyncio.run(re_.refresh_focuser(_cfg(tmp_path), Old())) is None


def test_twilight_af_carries_the_refresh_gate(tmp_path, monkeypatch):
    script = tmp_path / "reentry-gate.cmd"
    script.write_text("@echo off\n", encoding="ascii")
    monkeypatch.setenv("PS_REENTRY_OPTIMIZE", "advise")
    monkeypatch.setenv("PS_REENTRY_GATE_SCRIPT", str(script))
    from tests.test_scheduler.test_ps92_sequence import _seq
    seq = _seq(guided=False)
    items = list(_exec_items(seq))
    gates = [i for i, it in enumerate(items)
             if 'refresh --label="twilight"' in str(it.get("Script", ""))]
    assert len(gates) == 1
    i_af = next(i for i, it in enumerate(items) if "RunAutofocus" in it.get("$type", ""))
    assert gates[0] < i_af
    assert "MoveFocuserAbsolute" in items[gates[0] + 1].get("$type", "")
    assert not [f for f in lint(seq).findings if f.rule == "reentry-gate"]


def test_twilight_refresh_absent_without_gate_script(monkeypatch):
    monkeypatch.setenv("PS_REENTRY_GATE_SCRIPT", "")
    from tests.test_scheduler.test_ps92_sequence import _seq
    assert 'refresh --label=' not in json.dumps(_seq(guided=False))


def test_af_stall_page_says_driver_not_usb():
    streak = [{"points": 8, "hfr_zero": 8, "positions": [5507], "start": NOW,
               "finished": False}] * 3
    for txt in af_stall.causes(streak, {"Position": 5507}):
        assert "USB" not in txt and "hardware" not in txt
    assert any("driver" in t for t in af_stall.causes(streak, {"Position": 5507}))


def test_pilot_focuser_verdict_is_not_hardware(tmp_path):
    cfg = _cfg(tmp_path)
    dec = npl.decide(cfg, {"family": "focuser", "rig": "rc16", "confidence": "high",
                           "cause": "focuser"}, {"guided": False})
    assert dec["kind"] == "human"
    assert "hardware fault" in dec["why"] and "not a hardware fault" in dec["why"]
    assert "USB" not in dec["what"] and "reconnect" in dec["what"]


def test_force_respects_mode_and_count(tmp_path):
    cfg = _cfg(tmp_path)
    paused = SimpleNamespace(state="PAUSED_UNSAFE", plan={"night_of": "2026-12-04"})
    r = asyncio.run(fr.force(cfg, paused, "rc16", "soft subs", io=object(), now=NOW))
    assert r["action"] == "skipped" and "PAUSED_UNSAFE" in r["detail"]
    running = SimpleNamespace(state="RUNNING", plan={"night_of": "2026-12-04"})
    st = fr.load_state(cfg, "2026-12-04")
    st["rigs"]["rc16"] = {"count": 3, "done": {"t": "2026-12-05T01:00:00Z"}}
    fr.save_state(cfg, st)
    r = asyncio.run(fr.force(cfg, running, "rc16", "soft subs", io=object(), now=NOW))
    assert r["action"] == "skipped" and "max 3" in r["detail"]
    assert fr.used({"done": {"t": "x"}}) == 1 and fr.used({}) == 0
