"""PS-296: guider_app (phd2 | metaguide | none), so PhotonScript stops
assuming PHD2 (Jeremy, 2026-12-04: "no thank you on PHD", try MetaGuide).

Pinned here: the shared helper (names, NINA guider info parsing, per-sub RMS
from NINA samples); with guider_app metaguide no PHD2 app is expected or
launched, no self-test or calibration slot, preflight skips the PHD2 checks,
the readiness gate is the commissioning test keyed "metaguide", verdicts
name the guider, and the agent takes guide state and RMS from NINA. The
default (phd2) is unchanged.
"""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from photonscript.scheduler import app_lifecycle as al
from photonscript.scheduler import guided_commission as gc
from photonscript.scheduler import guided_readiness as gr
from photonscript.scheduler import nina_sequence_json as nsj
from photonscript.shared import guider as g
from photonscript.shared.config import PhotonScriptConfig

NOW = datetime(2026, 12, 6, 0, 30)


def _cfg(tmp_path, **kw):
    return PhotonScriptConfig(_env_file=None, data_dir=str(tmp_path), **kw)


# ---- the helper ---------------------------------------------------------------

def test_guider_app_names_and_default():
    assert g.guider_app(SimpleNamespace()) == "phd2"
    assert g.guider_app(SimpleNamespace(guider_app="MetaGuide")) == "metaguide"
    assert g.guider_app(SimpleNamespace(guider_app="Meta Guide")) == "metaguide"
    assert g.guider_app(SimpleNamespace(guider_app="nonsense")) == "phd2"
    assert g.label(SimpleNamespace(guider_app="metaguide")) == "MetaGuide"
    assert g.uses_phd2(SimpleNamespace(guider_app="phd2"))
    assert not g.uses_phd2(SimpleNamespace(guider_app="none"))
    assert g.commission_key(SimpleNamespace(guider_app="phd2")) is None
    assert g.commission_key(SimpleNamespace(guider_app="metaguide")) == "metaguide"


def test_nina_view_parses_state_and_rms():
    v = g.nina_view({"Response": {
        "Connected": True, "Name": "MetaGuide", "State": "Guiding",
        "RMSError": {"RA": {"Pixel": 1.0, "Arcseconds": 0.3},
                     "Dec": {"Pixel": 1.2, "Arcseconds": 0.4},
                     "Total": {"Pixel": 1.6, "Arcseconds": 0.5}}}})
    assert v["readable"] and v["connected"] and v["name"] == "MetaGuide"
    assert v["state"] == "guiding" and v["rms_total_arcsec"] == 0.5
    # no Total: from RA and Dec
    v = g.nina_view({"State": "LostLock",
                     "RMSError": {"RA": {"Arcseconds": 0.3}, "Dec": {"Arcseconds": 0.4}}})
    assert v["state"] == "lost_star" and v["rms_total_arcsec"] == pytest.approx(0.5)
    # disconnected reads stopped; junk is unreadable
    assert g.nina_view({"Connected": False, "State": "Guiding"})["state"] == "stopped"
    assert not g.nina_view(None)["readable"]
    assert g.nina_state("Looping") == "stopped"
    assert g.nina_state("Calibrating") == "calibrating"


def test_name_matches():
    c = SimpleNamespace(guider_app="metaguide")
    assert g.name_matches(c, "MetaGuide") is True
    assert g.name_matches(c, "PHD2") is False
    assert g.name_matches(c, None) is None
    assert g.name_matches(SimpleNamespace(guider_app="none"), "PHD2") is None


def test_window_rms_from_nina_samples():
    s = [(100.0, "guiding", 0.6), (110.0, "guiding", 0.8), (120.0, "lost_star", None),
         (130.0, "guiding", 1.0), (200.0, "guiding", 5.0)]
    r = g.window_rms(s, 100.0, 150.0)
    assert r == {"rms_arcsec": 0.8, "frames": 4, "drops": 1}
    assert g.window_rms(s, 300.0, 400.0)["rms_arcsec"] is None
    assert g.window_rms(None, 0, 1) == {"rms_arcsec": None, "frames": 0, "drops": 0}


# ---- apps, launch, sequence, preflight ---------------------------------------------

def test_no_phd2_app_expected_or_launched(tmp_path):
    mg = _cfg(tmp_path, guider_app="metaguide", piggyback_enabled=False)
    assert "phd2" not in al.expected(mg, True)
    assert al.launch_settings(mg)["phd2_enabled"] is False
    ph = _cfg(tmp_path, piggyback_enabled=False)
    assert al.expected(ph, True) == ["nina1", "phd2"]
    assert al.launch_settings(ph)["phd2_enabled"] is True


def test_selftest_slot_is_phd2_only(tmp_path):
    on = dict(phd2_selftest_enabled=True, phd2_selftest_script="C:/x/selftest.ps1")
    assert nsj._selftest_script(_cfg(tmp_path, **on)) == "C:/x/selftest.ps1"
    assert nsj._selftest_script(_cfg(tmp_path, guider_app="metaguide", **on)) is None


def test_launcher_skips_phd2_when_not_the_guider():
    from pathlib import Path
    ps1 = (Path(__file__).resolve().parents[2] / "deploy" / "observatory-apps.ps1"
           ).read_text(encoding="utf-8")
    assert "$launch.phd2_enabled" in ps1
    assert "PHD2 not launched: guider_app is not phd2 (PS-296)" in ps1


def test_preflight_skips_the_phd2_checks():
    from pathlib import Path

    from photonscript.scheduler import preflight as pf
    src = Path(pf.__file__).read_text(encoding="utf-8")
    assert "if not uses_phd2(config):   # PS-296" in src


# ---- readiness and commissioning -------------------------------------------------

def test_readiness_with_metaguide_blocks_only_on_commissioning(tmp_path):
    cfg = _cfg(tmp_path, guider_app="metaguide")
    r = gr.build(cfg, NOW, night="2026-12-05")
    assert r["guider_app"] == "metaguide" and r["status"] == "blocked"
    ids = [i["id"] for i in r["items"]]
    assert "commission" in ids and "audit" not in ids and "selftest" not in ids
    blk = [i for i in r["items"] if i["level"] == gr.BLOCKER]
    assert [i["id"] for i in blk] == ["commission"]
    assert "MetaGuide" in blk[0]["what"] and r["camera"]["id"] == "metaguide"


def test_readiness_with_metaguide_ready_after_a_pass(tmp_path):
    cfg = _cfg(tmp_path, guider_app="metaguide")
    gc._record(cfg, "metaguide", "2026-12-05",
               {"verdict": "pass", "rms_arcsec": 0.9, "n_guided": 4,
                "guided_min": 20.0, "why": "ok"}, NOW)
    r = gr.build(cfg, NOW, night="2026-12-06")
    assert r["status"] == "ready" and r["ready"]
    # the PHD2 camera's record is separate
    assert gc.commissioned(cfg, "asi174mm_mini") is None
    assert gc.current_camera(cfg) == "metaguide"


def test_readiness_with_no_guider_is_blocked(tmp_path):
    r = gr.build(_cfg(tmp_path, guider_app="none"), NOW, night="2026-12-05")
    assert r["status"] == "blocked"
    assert "guider_app_none" in [i["id"] for i in r["items"]]


def test_phd2_readiness_unchanged(tmp_path):
    r = gr.build(_cfg(tmp_path), NOW, audit=None, night="2026-12-05")
    assert "guider_app" not in r
    assert "audit" in [i["id"] for i in r["items"]]


def _sub(t, state="guiding", rms=0.6, exp=300.0):
    return {"rig": "rc16", "type": "LIGHT", "t": t.isoformat() + "Z",
            "date_obs": t.isoformat(), "exp_s": exp, "guide_state": state,
            "guide_rms": rms, "ecc": 0.4}


def test_commission_verdict_names_the_guider(tmp_path):
    cfg = _cfg(tmp_path, guider_app="metaguide")
    t0 = datetime(2026, 10, 27, 1, 0)
    stopped = [_sub(t0 + timedelta(minutes=6 * i), state="stopped", rms=None)
               for i in range(5)]
    t = gc.judge(cfg, stopped, datetime(2026, 10, 27, 1, 50))
    assert t["verdict"] == "fail" and "MetaGuide is not guiding" in t["why"]


# ---- the agent ---------------------------------------------------------------------

class _Nina:
    def __init__(self, payload):
        self.payload = payload

    async def get_guider_info(self):
        return self.payload


def _agent(cfg, payload):
    from photonscript.telescope_agent.agent import TelescopeAgent
    a = TelescopeAgent.__new__(TelescopeAgent)
    a.config = cfg
    a.rig = "rc16"
    a.nina = _Nina(payload)
    from photonscript.shared.models import TelescopeState
    a.state = TelescopeState()
    a._events = SimpleNamespace(change=lambda *x, **k: None, rms=lambda *x, **k: None)
    return a


def test_agent_takes_guide_state_and_rms_from_nina(tmp_path):
    cfg = _cfg(tmp_path, guider_app="metaguide")
    a = _agent(cfg, {"Connected": True, "Name": "MetaGuide", "State": "Guiding",
                     "RMSError": {"Total": {"Arcseconds": 0.7}}})
    asyncio.run(a._poll_nina_guider())
    assert str(a.state.guiding.state.value) == "guiding"
    assert a.state.guiding.rms_total_arcsec == 0.7
    assert len(a._nina_guide_samples) == 1
    t = a._nina_guide_samples[0][0]
    start = datetime.utcfromtimestamp(t - 10)
    assert a._guide_rms_for(start, 60)["rms_arcsec"] == 0.7


def test_agent_leaves_nina_alone_with_phd2(tmp_path):
    a = _agent(_cfg(tmp_path), {"State": "Guiding"})
    asyncio.run(a._poll_nina_guider())
    assert getattr(a, "_nina_guide_samples", None) is None


def test_agent_phd2_monitor_returns_at_once_without_phd2(tmp_path):
    a = _agent(_cfg(tmp_path, guider_app="metaguide"), {})
    a._running = True
    asyncio.run(asyncio.wait_for(a._phd2_monitor(), 2))
