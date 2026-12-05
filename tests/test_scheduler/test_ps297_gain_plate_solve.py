"""PS-297: no false "Settings wrong: RC16 camera gain 300" after a plate
solve (2026-12-04, 20:33 ET page).

NINA's camera keeps the gain of its last exposure. The ledger snapshot at
01:33:22Z came right after a Center whose 20 s plate-solve exposure ran at
profile.PlateSolveSettings.Gain (300), so devices.camera.Gain read 300 while
every light sets Gain 200 per exposure. A gain rule with transient_paths
reads info (with a note) when the miss equals the plate-solve gain; any
other wrong gain still fails.
"""
from photonscript.scheduler import settings_ledger as sl
from tests.test_scheduler.test_settings_ledger import _cfg, _nina_collector, _row, _take, pushes  # noqa: F401


def _gain(g):
    def fn(fx):
        fx["devices"]["camera"]["Response"]["Gain"] = g
    return fn


def test_gain_left_by_plate_solve_is_info_not_fail(tmp_path, pushes):  # noqa: F811
    cfg = _cfg(tmp_path, default_gain=200)
    r = _take(cfg, nina1=_nina_collector("nina1", _gain(300)))
    row = _row(r, "nina1_camera_gain")
    assert row["status"] == "info" and row["current"] == "300"
    assert "plate-solve gain" in row["note"]
    ps = _row(r, "ps_gain_matches_nina1")
    assert ps["status"] == "info" and "plate-solve gain" in ps["note"]
    assert not any("camera gain" in p for p in pushes)


def test_other_wrong_gain_still_fails(tmp_path, pushes):  # noqa: F811
    cfg = _cfg(tmp_path, default_gain=200)
    r = _take(cfg, nina1=_nina_collector("nina1", _gain(120)))
    assert _row(r, "nina1_camera_gain")["status"] == "fail"
    assert _row(r, "ps_gain_matches_nina1")["status"] == "warn"


def test_right_gain_passes(tmp_path, pushes):  # noqa: F811
    cfg = _cfg(tmp_path, default_gain=200)
    r = _take(cfg, nina1=_nina_collector("nina1"))
    assert _row(r, "nina1_camera_gain")["status"] == "pass"


def test_transient_match_helper_and_lint(tmp_path):
    r = {"transient_paths": ["profile.PlateSolveSettings.Gain"]}
    s = {"profile": {"PlateSolveSettings": {"Gain": 300}}}
    assert sl.transient_match(r, s, 300)
    assert sl.transient_match(r, s, 250) is None
    assert sl.transient_match({}, s, 300) is None
    bad = {"rule": [{"id": "x", "app": "nina1", "label": "x", "path": "a",
                     "equals": 1, "severity": "fail", "why": "w", "fix": "f",
                     "transient_paths": "profile.PlateSolveSettings.Gain"}]}
    assert any("transient_paths" in e for e in sl.lint_rules(bad))
    ids = {x["id"]: x for x in sl.load_rules(_cfg(tmp_path)).get("rule", [])}
    for rid in ("nina1_camera_gain", "nina2_camera_gain", "ps_gain_matches_nina1"):
        assert ids[rid]["transient_paths"] == ["profile.PlateSolveSettings.Gain"]
