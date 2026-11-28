"""focus_model_window_nights: fit only the last N nights of RC16 AFs.

2026-11-28 held-out test on the RC16 (23 nights since 11-01, each night
predicted from the nights before it): the live model (full history,
counter-shift re-anchoring) missed the evening AF by 193 steps mean abs;
a raw 14-night window with no counter frame by 49. The detector had been
taking the seasonal cooling (about 25 C x 47 steps/C) for 30 counter
shifts, so the framed fit's slope fell to -3.6 steps/C."""
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from photonscript.scheduler import focus_model as fm
from photonscript.shared.config import PhotonScriptConfig


def _cfg(tmp_path, **kw):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    kw.setdefault("focus_counter_epoch", "")
    return PhotonScriptConfig(_env_file=None, data_dir=str(data), **kw)


def _pt(when, pos, temp, f="L"):
    return {"filter": f, "temp": temp, "rig": "rc16", "position": pos,
            "r2": 0.98, "step": 110,
            "time": when.strftime("%Y-%m-%dT%H:%M:%S") + ".0-07:00"}


def _nights(n=30):
    """n nights from 2026-10-30; the focus slope is +47 steps/C now and
    the first 16 nights carry a 500-step offset (an old counter frame)."""
    pts = []
    for k in range(n):
        d = datetime(2026, 10, 30, 18, 30) + timedelta(days=k)
        old = 500 if k < n - 14 else 0
        for i in range(6):
            t = 14.0 - 1.4 * i
            pts.append(_pt(d + timedelta(minutes=70 * i),
                           round(5000 + 47 * (t - 10) + old), t))
    return pts


def test_default_keeps_every_point(tmp_path):
    cfg = _cfg(tmp_path)
    pts = _nights()
    assert fm.window_points(pts, cfg) == pts


def test_window_keeps_the_last_n_nights(tmp_path):
    cfg = _cfg(tmp_path, focus_model_window_nights=14)
    kept = fm.window_points(_nights(), cfg)
    nights = {(fm._when(p) - timedelta(hours=12)).date() for p in kept}
    assert len(nights) == 14
    # an AF after midnight belongs to the evening's night
    assert len(kept) == 14 * 6


def test_window_fit_recovers_the_slope(tmp_path):
    pts = _nights()
    cfg = _cfg(tmp_path, focus_model_window_nights=14)
    (Path(cfg.data_dir) / fm.POINTS_FILE).write_text(json.dumps(pts))
    model = fm.fit(fm._rc16_points(cfg))
    assert model["slope_steps_per_c"] == pytest.approx(47, abs=1)
    assert model["sigma_steps"] < 5
    full = fm.fit(fm._rc16_points(_cfg(tmp_path / "b")) or pts)
    assert full["sigma_steps"] > model["sigma_steps"]


def test_bad_setting_means_all(tmp_path):
    cfg = _cfg(tmp_path)
    object.__setattr__(cfg, "focus_model_window_nights", "x")
    pts = _nights(3)
    assert fm.window_points(pts, cfg) == pts
