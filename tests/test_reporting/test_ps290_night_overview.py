"""PS-290: the whole-night overview chart for the morning report email."""

import json
from datetime import datetime, timedelta, timezone

from PIL import Image

from photonscript.reporting import night_overview as no

NIGHT = "2026-11-30"
T0 = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)


def _z(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _sub(rig, target, filt, minute, exp_s, fwhm, ecc, ok=True, **kw):
    a = T0 + timedelta(minutes=minute)
    s = {"rig": rig, "target": target, "filter": filt, "exp_s": exp_s,
         "start_utc": _z(a), "end_utc": _z(a + timedelta(seconds=exp_s)),
         "fwhm_arcsec": fwhm, "ecc": ecc, "passed_qa": ok,
         "reason": "" if ok else "FWHM 9.0 > 5.5", "stars": 150, "sky_e_s": 0.4}
    s.update(kw)
    return s


def _night():
    subs = []
    targets = ["Andromeda Galaxy", "Pacman Nebula", "NGC 604", "M33 Core P1",
               "M33 Core P2", "Soul Nebula"]
    m = 40
    for i, t in enumerate(targets):
        for k in range(6):
            subs.append(_sub("rc16", t, "Ha" if i % 2 else "L", m, 240,
                             9.0 if k == 5 else 4.0 + 0.1 * k, 0.45, ok=k != 5))
            subs.append(_sub("piggyback", t, "OSC", m, 300, 7.0 + 0.2 * k, 0.3))
            m += 5
    # a soft Piggy stretch well over the usual 10" top of the row
    for k in range(10):
        subs.append(_sub("piggyback", "Soul Nebula", "OSC", m + 5 * k, 300, 12.0 + 0.1 * k, 0.35))
    subs.append(_sub("rc16", "Tracking test Dawn (NGC 2419)", "L", 600, 30, 5.0, 0.4, test=True))
    run = {"subs": subs,
           "plan": {"dusk_utc": _z(T0 + timedelta(minutes=36)),
                    "dawn_utc": _z(T0 + timedelta(hours=11, minutes=34)),
                    "saved_at": _z(T0 + timedelta(hours=5, minutes=44))}}

    def seg(state, label, a, b):
        return {"state": state, "label": label,
                "start": _z(T0 + timedelta(minutes=a)), "end": _z(T0 + timedelta(minutes=b))}
    tl = {"rows": [
        {"id": "mount", "segments": [seg("tracking", "", 30, 640), seg("slewing", "", 100, 101),
                                     seg("parked", "", 640, 700)]},
        {"id": "rc16", "segments": [seg("autofocus", "Run Autofocus", 35, 40),
                                    seg("exposing", "Take Exposure", 40, 600),
                                    seg("other", "Park Scope", 640, 641)]},
        {"id": "piggyback", "segments": [seg("exposing", "Take Exposure", 40, 600)]},
    ]}
    return run, tl


def test_draws_a_png_with_counts_and_notes(tmp_path):
    run, tl = _night()
    rj, tj = tmp_path / "run.json", tmp_path / "tl.json"
    rj.write_text(json.dumps(run), encoding="utf-8")
    tj.write_text(json.dumps(tl), encoding="utf-8")
    notes = {"events": [[_z(T0 + timedelta(hours=3)), "pointing jump"]],
             "callouts": [{"row": "fwhm", "rig": "rc16", "at": _z(T0 + timedelta(hours=6)),
                           "text": "both rigs soft together, likely seeing"},
                          {"row": "stars", "rig": "rc16", "at": _z(T0 + timedelta(hours=11, minutes=50)),
                           "text": "a callout at the right edge stays on the chart"}],
             "cal_span": [_z(T0 + timedelta(minutes=36)), _z(T0 + timedelta(minutes=40)), "focus cal"]}
    out, counts = no.draw_night(NIGHT, str(tmp_path / "out"), notes=notes,
                                run_json=str(rj), timeline_json=str(tj))
    im = Image.open(out)
    assert im.width == 2800 and im.height > 2000
    assert counts["rc16"]["kept"] == 30 and counts["rc16"]["rejected"] == 6
    assert counts["rc16"]["tests"] == 1 and counts["rc16"]["n"] == 36
    assert counts["piggyback"]["kept"] == 46


def test_draw_night_needs_a_source(tmp_path):
    try:
        no.draw_night(NIGHT, str(tmp_path))
    except ValueError as e:
        assert "scope URL" in str(e)
    else:
        raise AssertionError("expected a ValueError")


def test_fwhm_range_widens_for_a_soft_night_up_to_the_gate():
    # the usual night stays on the usual range
    assert no.fwhm_range([6.5, 7.0, 7.4, 8.0], (5.5, 10.0), 15.0) == (5.5, 10.0)
    # 2026-11-30: a soft second half, the Piggy row grows to fit it
    lo, hi = no.fwhm_range([7.0] * 20 + [12.0] * 20, (5.5, 10.0), 15.0)
    assert lo == 5.5 and hi == 13.0
    # never past 1.15 x the gate: far-out rejects stay pinned at the top
    assert no.fwhm_range([30.0] * 10, (5.5, 10.0), 15.0)[1] == 18.0
    # a sharper night than the usual floor widens downward
    assert no.fwhm_range([2.0] * 10, (2.5, 10.0), 5.5)[0] == 1.8
    assert no.fwhm_range([], (2.5, 10.0), 5.5) == (2.5, 10.0)


def test_six_targets_get_six_colours():
    names = ["Andromeda Galaxy", "Pacman", "NGC 604", "M33 P1", "M33 P2", "Soul"]
    cols = no.target_colours(names)
    assert len({c[0] for c in cols.values()}) == 6


def test_kept_hours_count_kept_and_borderline_science_only():
    t0, t1 = T0, T0 + timedelta(hours=12)
    subs = [_sub("rc16", "Soul Nebula", "Ha", 60, 3600, 4.0, 0.4),
            _sub("rc16", "Soul Nebula", "Ha", 120, 1800, 4.0, 0.4),
            _sub("rc16", "Soul Nebula", "Ha", 180, 1800, 9.0, 0.4, ok=False),
            _sub("rc16", "Tracking test", "L", 200, 1800, 4.0, 0.4, test=True)]
    for s, c in zip(subs, ("kept", "borderline", "rejected", "kept")):
        s["_cls"] = c
    pts = no.kept_hours_series(subs, "rc16", t0, t1)
    assert [round(h, 2) for _, h in pts] == [0.0, 1.0, 1.5]


def test_ps302_flats_bar_covers_the_flat_exposures_only():
    """2026-12-05: the Piggy cover closed at the 06:04 park, flats ran near
    dawn, the cover opened at 12:38; the bar must not span 06:04 to 12:38."""
    def seg(state, label, a, b):
        return {"state": state, "label": label,
                "start": _z(T0 + timedelta(minutes=a)), "end": _z(T0 + timedelta(minutes=b))}
    segs = [seg("other", "Close Flat Panel Cover", 300, 301),
            seg("waiting", "Wait", 301, 650),
            seg("exposing", "Take Exposure", 650, 652),
            seg("exposing", "Take Exposure", 660, 662),
            seg("other", "Open Flat Panel Cover", 700, 701),
            seg("other", "Close Flat Panel Cover", 710, 711)]   # a close with no exposure
    flats = no.derive_activity(segs)[4]
    assert flats == [(T0 + timedelta(minutes=650), T0 + timedelta(minutes=662))]


def test_ps302_flats_colour_is_not_green():
    r, g, b = no.ACT["flats"]
    assert not (g > r and g > b)


def _safety_tl(src="history", windows=((0, 7), (156, 239)), key=True):
    def seg(a, b):
        return {"state": "unsafe", "label": None,
                "start": _z(T0 + timedelta(minutes=a)), "end": _z(T0 + timedelta(minutes=b))}
    tl = {"t0": _z(T0 - timedelta(hours=6)), "t1": _z(T0 + timedelta(hours=11, minutes=50)),
          "rows": []}
    if windows:
        tl["rows"].append({"id": "safety", "source": src,
                           "segments": [seg(a, b) for a, b in windows]})
    if key:
        tl["safety_source"] = src
    return tl


def test_ps303_safety_row_unsafe_windows_and_safe_between():
    """2026-12-06: roof closed to 01:07 and 03:36 to 06:59 UTC, safe between."""
    t1 = T0 + timedelta(hours=12)
    segs = no.safety_segments(_safety_tl(), T0, t1)
    m = lambda k: T0 + timedelta(minutes=k)
    assert segs == [("unsafe", m(0), m(7)), ("safe", m(7), m(156)),
                    ("unsafe", m(156), m(239)), ("safe", m(239), m(710)),
                    ("unknown", m(710), t1)]


def test_ps303_no_unsafe_window_is_safe_only_with_the_history():
    t1 = T0 + timedelta(hours=12)
    assert no.safety_segments(_safety_tl(windows=()), T0, t1)[0][0] == "safe"
    # an older scope (no safety_source) with no unsafe window: unknown, not safe
    assert no.safety_segments(_safety_tl(windows=(), key=False), T0, t1) == [("unknown", T0, t1)]
    # the Pushover fallback knows only the closed windows
    states = {st for st, _, _ in no.safety_segments(
        _safety_tl(src="notifications"), T0, t1)}
    assert states == {"unsafe", "unknown"}


def test_ps303_chart_draws_the_safety_row_on_top(tmp_path):
    run, tl = _night()
    tl.update(_safety_tl(windows=((0, 30), (640, 720))))
    tl["rows"] = _night()[1]["rows"] + _safety_tl(windows=((0, 30), (640, 720)))["rows"]
    out = tmp_path / "n.png"
    no.render(run, tl, NIGHT, str(out))
    im = Image.open(out).convert("RGB")
    px = {c for _, c in im.getcolors(maxcolors=1 << 24)}
    assert tuple(no.SAFETY["safe"]) in px and tuple(no.SAFETY["unsafe"]) in px
