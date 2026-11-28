"""2026-11-28: same-night AF pairs beat the model's intercept offset.

Night 11-27 on the RC16: the focus model put Ha at +83 steps from L
(intercept difference over 64 Ha AFs, mostly older nights) while two
same-night L/Ha pairs read -104 and -81, and the night's Ha AF landed
-167 from the table. The smart AF policy moved Ha blocks by the model's
+83. OIII/SII pairs from 2026-10-06 (+79/+85) had the opposite sign to every
later night (-52 to -161) and dragged the medians.

Now: focus_table.pair_offsets clips outlier pairs (>= 3 pairs, never the
newest night), the table and af_policy.offset_table use >= 2 agreeing pairs
over a model offset a CFZ away (not measured, the block still AFs), and
>= 3 pairs make the offset measured (source "pairs")."""
import json
from datetime import datetime, timedelta
from pathlib import Path

from photonscript.scheduler import af_policy
from photonscript.scheduler import focus_model as fm
from photonscript.scheduler import focus_table as ft
from photonscript.shared.config import PhotonScriptConfig


def _cfg(tmp_path, **kw):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    kw.setdefault("focus_counter_epoch", "")
    return PhotonScriptConfig(_env_file=None, data_dir=str(data), **kw)


def _pt(f, when, pos, temp=10.0):
    return {"filter": f, "temp": temp, "rig": "rc16", "position": pos,
            "r2": 0.98, "step": 110, "duration_s": 180.0,
            "time": when.strftime("%Y-%m-%dT%H:%M:%S") + ".0-07:00"}


def _store(cfg, pts):
    (Path(cfg.data_dir) / fm.POINTS_FILE).write_text(json.dumps(pts))


def _items(*pairs):
    return [(n, d) for n, d in pairs]


class TestClipPairs:
    def test_old_opposite_sign_pair_is_dropped(self):
        oiii = _items(("2026-10-06", 79), ("2026-11-23", -52),
                      ("2026-11-27", -106), ("2026-11-27", -92))
        kept, rej = ft._clip_pairs(oiii)
        assert rej == [("2026-10-06", 79)] and len(kept) == 3
        sii = _items(("2026-10-06", 85), ("2026-11-27", -161),
                     ("2026-11-27", -131))
        kept, rej = ft._clip_pairs(sii)
        assert rej == [("2026-10-06", 85)]

    def test_two_pairs_are_never_clipped(self):
        assert ft._clip_pairs(_items(("a", 85), ("b", -161)))[1] == []

    def test_newest_night_is_never_clipped(self):
        items = _items(("2026-11-01", -100), ("2026-11-02", -110),
                       ("2026-11-03", -95), ("2026-11-28", 200))
        kept, rej = ft._clip_pairs(items)
        assert rej == [] and len(kept) == 4

    def test_agreeing_pairs_within_the_floor_stay(self):
        items = _items(("a", -60), ("b", -100), ("c", -160))
        assert ft._clip_pairs(items)[1] == []


class TestOffsetFor:
    MODEL = {"offsets": {"Ha": {"steps": 83, "n": 64, "n_ref": 627,
                                "se": 5.9}}}

    def test_two_pairs_beat_a_model_a_cfz_away(self):
        pairs = {"Ha": {"steps": -92, "n": 2, "se": 11.5}}
        o = ft._offset_for("Ha", "L", pairs, self.MODEL, {}, 110)
        assert o["source"] == "pairs (few)" and o["steps"] == -92
        assert "disagrees" in o["note"]

    def test_model_stays_when_pairs_agree(self):
        pairs = {"Ha": {"steps": 40, "n": 2, "se": 11.5}}
        o = ft._offset_for("Ha", "L", pairs, self.MODEL, {}, 110)
        assert o["source"] == "model" and o["steps"] == 83

    def test_one_pair_does_not_beat_the_model(self):
        pairs = {"Ha": {"steps": -92, "n": 1, "se": None}}
        o = ft._offset_for("Ha", "L", pairs, self.MODEL, {}, 110)
        assert o["source"] == "model" and "pair" in o["note"]


def _night_11_27(n_ha_pairs=2):
    """Old Ha AFs far above L (the model reads ~+120) plus tonight's
    calibration pairs at about -92."""
    pts = []
    t0 = datetime(2026, 11, 1, 20, 0)
    for k in range(8):                       # older nights: L and Ha apart
        d = t0 + timedelta(days=k)
        pts.append(_pt("L", d, 5000))
        pts.append(_pt("L", d + timedelta(hours=2), 5004))
        pts.append(_pt("L", d + timedelta(hours=4), 4996))
        pts.append(_pt("Ha", d + timedelta(hours=6), 5120))
    c = datetime(2026, 11, 27, 22, 0)
    deltas = [-104, -81, -95][:n_ha_pairs]
    for i, dlt in enumerate(deltas):
        w = c + timedelta(minutes=20 * i)
        pts.append(_pt("L", w, 5000))
        pts.append(_pt("Ha", w + timedelta(minutes=5), 5000 + dlt))
    return pts


class TestAfPolicyOffsets:
    def test_disagreeing_pairs_replace_the_model_but_keep_the_af(
            self, tmp_path):
        cfg = _cfg(tmp_path, focus_filter_offsets="Ha:120,OIII:120,SII:120")
        pts = _night_11_27(2)
        _store(cfg, pts)
        model = fm.fit(fm._rc16_points(cfg))
        assert model["offsets"]["Ha"]["steps"] > 40       # the bad model
        tab = af_policy.offset_table(cfg, "L", model)
        assert tab["Ha"]["source"] == "pairs (few)"
        assert tab["Ha"]["measured"] is False
        assert -110 <= tab["Ha"]["steps"] <= -80

    def test_three_pairs_make_it_measured(self, tmp_path):
        cfg = _cfg(tmp_path)
        _store(cfg, _night_11_27(3))
        model = fm.fit(fm._rc16_points(cfg))
        tab = af_policy.offset_table(cfg, "L", model)
        assert tab["Ha"]["source"] == "pairs" and tab["Ha"]["measured"]
        assert tab["Ha"]["steps"] == -95

    def test_no_points_keeps_the_model_path(self, tmp_path):
        cfg = _cfg(tmp_path)
        model = {"ref_filter": "L", "offsets": {
            "Ha": {"steps": 83, "n": 64, "n_ref": 627}}}
        tab = af_policy.offset_table(cfg, "L", model)
        assert tab["Ha"]["source"] == "model" and tab["Ha"]["steps"] == 83
