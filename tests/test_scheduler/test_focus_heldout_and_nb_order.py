"""2026-11-28: held-out focus trust, SII-first narrowband order, and the
18-run calibration cap.

Held-out: the RC16 in-sample scatter (58) was circular while the counter
detector re-anchored points to agree with the fit; trust is now judged on
each recent night predicted from the nights before it (heldout_error)."""
import json
import random
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from photonscript.scheduler import armer as armer_mod
from photonscript.scheduler import focus_model as fm
from photonscript.scheduler import target_planner as tpl
from photonscript.shared.config import PhotonScriptConfig


def _cfg(tmp_path, **kw):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    kw.setdefault("focus_counter_epoch", "")
    return PhotonScriptConfig(_env_file=None, data_dir=str(data), **kw)


def _nights(n=14, night_sd=0.0, af_sd=10.0, seed=4):
    random.seed(seed)
    pts = []
    for k in range(n):
        off = random.gauss(0, night_sd)
        d = datetime(2026, 11, 1, 18, 30) + timedelta(days=k)
        for i in range(8):
            t = 14.0 - i
            pts.append({"filter": "L", "temp": t, "rig": "rc16", "r2": 0.98,
                        "step": 110,
                        "position": round(5000 + 47 * (t - 10) + off
                                          + random.gauss(0, af_sd)),
                        "time": (d + timedelta(minutes=50 * i)).strftime(
                            "%Y-%m-%dT%H:%M:%S") + ".0-07:00"})
    return pts


class TestHeldOut:
    def test_small_night_offsets_give_a_small_heldout_error(self):
        ho = fm.heldout_error(_nights())
        assert ho and ho["nights"] == 9 and ho["sigma"] < 20

    def test_night_offsets_show_up_out_of_sample(self):
        ho = fm.heldout_error(_nights(night_sd=80, seed=5))
        fit_sigma = fm.fit(_nights(night_sd=80, seed=5))["sigma_steps"]
        assert ho["first_af_mean_abs"] > 30
        assert ho["sigma"] >= 0.8 * fit_sigma

    def test_too_few_nights(self):
        assert fm.heldout_error(_nights(n=6)) is None

    def test_trust_uses_the_heldout_scatter(self, tmp_path):
        cfg = _cfg(tmp_path, focus_cfz_steps=110)
        pts = _nights(night_sd=150, seed=6)
        (Path(cfg.data_dir) / fm.POINTS_FILE).write_text(json.dumps(pts))
        tr = fm.trust(cfg)
        assert tr["sigma_basis"] == "held-out" and tr["heldout"]
        assert tr["trusted"] is False
        assert any("held-out scatter" in r for r in tr["reasons"])

    def test_trust_passes_on_clean_nights(self, tmp_path):
        cfg = _cfg(tmp_path, focus_cfz_steps=110)
        (Path(cfg.data_dir) / fm.POINTS_FILE).write_text(
            json.dumps(_nights()))
        tr = fm.trust(cfg)
        assert tr["trusted"] is True and tr["sigma_basis"] == "held-out"


def _exp(f):
    return SimpleNamespace(filter_type=SimpleNamespace(value=f))


class TestNarrowbandOrder:
    def test_sii_first_keeps_broadband_places(self):
        ex = [_exp("G"), _exp("Ha"), _exp("L"), _exp("OIII"), _exp("SII")]
        out = tpl.order_narrowband(ex, "SII,OIII,Ha")
        assert [e.filter_type.value for e in out] == ["G", "SII", "L",
                                                      "OIII", "Ha"]

    def test_empty_order_is_unchanged(self):
        ex = [_exp("Ha"), _exp("SII")]
        assert tpl.order_narrowband(ex, "") is ex

    def test_unnamed_filters_follow(self):
        ex = [_exp("Ha"), _exp("OIII"), _exp("SII")]
        out = tpl.order_narrowband(ex, "sii")
        assert [e.filter_type.value for e in out] == ["SII", "Ha", "OIII"]


def test_calibration_cap_is_18_for_rgb_plus_narrowband():
    order = "L,R,G,B,L,R,G,B,L,SII,OIII,L,SII,Ha,L,SII,OIII,L"
    out = armer_mod.focus_cal_filters(order)
    assert armer_mod.FOCUS_CAL_MAX_AFS == 18
    assert out == order.split(",")
