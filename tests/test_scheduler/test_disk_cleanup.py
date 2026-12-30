"""PS-308: Disk tab cleanup rules (scheduler/disk_cleanup.py): classify
rejected subs, plan only capture-folder files, delete on an explicit apply,
and the free-space floor before an auto-arm."""
import asyncio
import json
import os
from datetime import datetime
from pathlib import Path

import pytest

from photonscript.shared.config import PhotonScriptConfig
from photonscript.scheduler import disk_cleanup as dc
from photonscript.scheduler import disk_usage as du
from photonscript.scheduler import runs

ROOT = Path(__file__).resolve().parents[2] / "photonscript" / "scheduler"
NOW = datetime(2026, 12, 9, 12, 0)
OLD, NEW = "2026-11-20", "2026-12-08"
S = {"categories": {"bad": True, "mapping": True, "test": False,
                    "borderline": False},
     "hfr_ratio": 1.5, "fwhm_ratio": 1.3, "ecc_max": 0.75,
     "min_age_days": 3, "free_floor_gb": 25.0, "auto": False}


def _card(*rows):
    return {"scorecard": {"v": "x", "verdict": "rejected", "rows": list(rows)}}


def _put(p: Path, n: int) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * n)
    return p


# --- classify ------------------------------------------------------------------

@pytest.mark.parametrize("rec,cat", [
    (_card(["ecc", 0.69, 0.65, "fail"]), "borderline"),
    (_card(["ecc", 0.81, 0.65, "fail"]), "bad"),
    (_card(["hfr", 20.0, 12.0, "fail"]), "bad"),
    (_card(["hfr", 14.0, 12.0, "fail"]), "borderline"),
    (_card(["fwhm", 7.5, 5.5, "fail"]), "bad"),
    (_card(["fwhm", 5.8, 5.5, "fail"]), "borderline"),
    (_card(["slew_straddle", 30, 0, "fail"]), "bad"),
    (_card(["ecc", 0.69, 0.65, "fail"], ["pointing", 40, 15, "fail"]), "bad"),
    (_card(["temp", 3.0, 1.0, "fail"]), "borderline"),
    ({"reason": "Eccentricity 0.69 > 0.65 (trailing/drift)"}, "borderline"),
    ({"reason": "Eccentricity 0.82 > 0.65 (trailing/drift)"}, "bad"),
    ({"reason": "exposed through an RC16 move for 30 s: RC16 move 02:20"}, "bad"),
    ({"reason": "Only 4 stars detected"}, "bad"),
    ({"reason": "rejected manually: soft"}, "bad"),
    ({"target": "Tracking test Dawn (NGC 2419)", "reason": "x"}, "test"),
    ({"target": "TPoint mapping", "reason": "x"}, "mapping"),
])
def test_classify(rec, cat):
    got, why = dc.classify(dict(rec, passed_qa=False), S)
    assert got == cat, (rec, got, why)
    assert why


# --- a small scope PC ----------------------------------------------------------

@pytest.fixture
def world(tmp_path, monkeypatch):
    cap1, cap2 = tmp_path / "NINA", tmp_path / "NINA-Piggyback"
    lib = tmp_path / "NINAShare" / "Library"
    cfg = PhotonScriptConfig(
        _env_file=None, data_dir=tmp_path / "data", image_watch_dir=str(cap1),
        piggyback_image_watch_dir=str(cap2), library_dir=str(lib),
        disk_thesky_autosave_dir=str(tmp_path / "sky"),
        disk_photonscript_dir=str(tmp_path / "ps"))
    f = {
        "bad": _put(cap1 / OLD / "M33" / "LIGHT" / "bad.fits", 1000),
        "border": _put(cap1 / OLD / "M33" / "LIGHT" / "border.fits", 2000),
        "liblink": _put(cap1 / OLD / "M33" / "LIGHT" / "liblink.fits", 3000),
        "good": _put(cap1 / OLD / "M33" / "LIGHT" / "good.fits", 4000),
        "pig": _put(cap2 / OLD / "M33" / "pig.fits", 5000),
        "recent": _put(cap1 / NEW / "M33" / "LIGHT" / "recent.fits", 6000),
    }
    os.link(f["liblink"], _put(lib / "x", 1).parent / "liblink.fits")
    os.remove(lib / "x")

    def rec(key, rig="rc16", **kw):
        p = f[key]
        return {"file": f"M33/LIGHT/{p.name}", "abs_path": str(p), "rig": rig,
                "target": "M33", "filter": "L", "passed_qa": False, **kw}
    old = [
        rec("bad", **_card(["ecc", 0.82, 0.65, "fail"])),
        rec("border", **_card(["ecc", 0.68, 0.65, "fail"])),
        rec("liblink", **_card(["slew_straddle", 40, 0, "fail"])),
        rec("good", passed_qa=True, reviewed=True),
        rec("pig", rig="piggyback", **_card(["slew_straddle", 50, 0, "fail"])),
    ]
    new = [rec("recent", **_card(["ecc", 0.9, 0.65, "fail"]))]
    rd = runs.runs_dir(cfg)
    rd.mkdir(parents=True, exist_ok=True)
    for night, rows in ((OLD, old), (NEW, new)):
        (rd / f"{night}_subs.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(dc, "_tonight", lambda c: NEW)
    du._mem.clear()
    dc._alerted.clear()
    du.save(cfg, *du.scan(cfg))
    yield cfg, f
    du._mem.clear()


def _names(p):
    return sorted(Path(x["paths"][0]).name for x in p["items"])


def test_plan_takes_only_clearly_bad_capture_only_old_files(world):
    cfg, f = world
    p = dc.plan(cfg, NOW)
    assert _names(p) == ["bad.fits", "pig.fits"]
    assert p["files"] == 2 and p["bytes"] == 6000 and p["plan_id"]
    sk = p["skipped"]
    assert sk["borderline (category off)"] == 1
    assert sk["linked from the Library or share (would sync to the desktop)"] == 1
    assert sk["tonight or newer than the minimum age"] == 1
    assert p["by_category"]["bad"]["files"] == 2
    sb = p["skipped_bytes"]
    assert sb["borderline (category off)"] == 2000 and set(sb) == set(sk)
    assert sum(sb.values()) == 2000 + 3000 + 6000


def test_reclaimable_counts_only_what_the_rules_delete(world):
    """PS-330: the Disk tab's number is the cleanup plan, not every reject
    or the old nights with good subs in them."""
    cfg, f = world
    rc = du.report(cfg, pending=set(), now=NOW)["reclaimable"]
    assert rc["rejected"]["freeable_bytes"] == 1000 + 2000 + 3000 + 5000 + 6000
    assert rc["cleanup"]["bytes"] == rc["total_bytes"] == dc.plan(cfg, NOW)["bytes"]
    assert [h["bytes"] for h in rc["cleanup"]["held_back"]] == [6000, 3000, 2000]
    cfg.disk_clean_borderline = True
    assert du.report(cfg, pending=set(), now=NOW)["reclaimable"]["total_bytes"] == 8000


def test_report_survives_a_failing_cleanup_plan(world, monkeypatch):
    cfg, f = world

    def boom(*a, **k):
        raise ValueError("bad log")
    monkeypatch.setattr(dc, "plan", boom)
    rc = du.report(cfg, pending=set(), now=NOW)["reclaimable"]
    assert rc["cleanup"]["ok"] is False and rc["total_bytes"] == 0


def test_borderline_and_min_age_settings(world):
    cfg, f = world
    cfg.disk_clean_borderline = True
    cfg.disk_clean_min_age_days = 0
    p = dc.plan(cfg, NOW)
    assert "border.fits" in _names(p)
    assert "recent.fits" not in _names(p)          # tonight, whatever the age


def test_a_sub_accepted_since_the_scan_drops_out(world):
    cfg, f = world
    p = runs.runs_dir(cfg) / f"{OLD}_subs.jsonl"
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"file": "M33/LIGHT/bad.fits", "abs_path": str(f["bad"]),
                             "rig": "rc16", "target": "M33", "passed_qa": True,
                             "reviewed": True}) + "\n")
    assert "bad.fits" not in _names(dc.plan(cfg, NOW))


def test_preview_never_deletes(world):
    cfg, f = world
    dc.preview(cfg, NOW)
    dc.plan_paths(cfg, NOW)
    assert all(p.exists() for p in f.values())


def test_apply_deletes_logs_and_refuses_a_stale_plan(world):
    cfg, f = world
    p = dc.plan(cfg, NOW)
    with pytest.raises(dc.StalePlan):
        dc.apply(cfg, "not-the-id", now=NOW, rescan=False)
    assert f["bad"].exists()
    r = dc.apply(cfg, p["plan_id"], now=NOW, rescan=False)
    assert r["ok"] and r["files"] == 2 and r["bytes"] == 6000
    assert not f["bad"].exists() and not f["pig"].exists()
    for k in ("border", "liblink", "good", "recent"):
        assert f[k].exists(), k
    log = dc.log_tail(cfg)
    assert log[0]["files"] == 2 and log[0]["by"] == "manual"
    assert dc.plan(cfg, NOW)["files"] == 0            # cache updated
    with pytest.raises(dc.StalePlan):
        dc.apply(cfg, p["plan_id"], now=NOW, rescan=False)


def test_apply_skips_a_file_whose_size_changed(world):
    cfg, f = world
    p = dc.plan(cfg, NOW)
    f["bad"].write_bytes(b"y" * 10)
    r = dc.apply(cfg, p["plan_id"], now=NOW, rescan=False)
    assert r["files"] == 1 and r["error_count"] == 1 and f["bad"].exists()


def test_no_scan_raises(tmp_path):
    cfg = PhotonScriptConfig(_env_file=None, data_dir=tmp_path / "d",
                             image_watch_dir=str(tmp_path / "n"))
    du._mem.clear()
    with pytest.raises(dc.NoScan):
        dc.plan(cfg, NOW)


# --- free-space floor ----------------------------------------------------------

def test_floor_alert_only_when_auto_is_off(world, monkeypatch):
    cfg, f = world
    monkeypatch.setattr(dc, "_free_bytes", lambda c: 10e9)
    r = dc.floor_check(cfg, NOW)
    assert r["below"] and r["cleaned"] is None and f["bad"].exists()
    monkeypatch.setattr(dc, "_free_bytes", lambda c: 90e9)
    assert dc.floor_check(cfg, NOW)["below"] is False


def test_floor_auto_applies_the_rules(world, monkeypatch):
    cfg, f = world
    cfg.disk_clean_auto = True
    monkeypatch.setattr(dc, "_free_bytes", lambda c: 10e9)
    monkeypatch.setattr(du, "refresh_bg", lambda c: False)
    r = dc.floor_check(cfg, NOW)
    assert r["cleaned"]["files"] == 2 and not f["bad"].exists()


def test_before_auto_arm_pushes_once_per_night(world, monkeypatch):
    cfg, f = world
    monkeypatch.setattr(dc, "_free_bytes", lambda c: 10e9)
    sent = []

    async def notify(c, msg, **kw):
        sent.append(msg)
    asyncio.run(dc.before_auto_arm(cfg, notify))
    asyncio.run(dc.before_auto_arm(cfg, notify))
    assert len(sent) == 1 and "under the 25 GB floor" in sent[0]
    assert f["bad"].exists()


def test_floor_zero_is_off(world, monkeypatch):
    cfg, f = world
    cfg.disk_free_floor_gb = 0
    monkeypatch.setattr(dc, "_free_bytes", lambda c: 1e9)
    assert dc.floor_check(cfg, NOW)["below"] is False


# --- endpoints -----------------------------------------------------------------

@pytest.fixture
def client(world, monkeypatch):
    from fastapi.testclient import TestClient
    from photonscript.scheduler import app
    cfg, f = world
    monkeypatch.setattr(app, "_config", cfg)
    monkeypatch.setattr(du, "refresh_bg", lambda c: False)
    tc = TestClient(app.app)
    tc.files = f
    return tc


def test_api_preview_apply_log(client):
    r = client.get("/api/disk/cleanup/preview")
    assert r.status_code == 200
    d = r.json()
    assert d["files"] == 2 and d["plan_id"] and len(d["sample"]) == 2
    paths = client.get("/api/disk/cleanup/paths").text.strip().splitlines()
    assert sorted(Path(x).name for x in paths) == ["bad.fits", "pig.fits"]
    bad = client.post("/api/disk/cleanup/apply", json={"plan_id": "nope"})
    assert bad.status_code == 409 and client.files["bad"].exists()
    ok = client.post("/api/disk/cleanup/apply", json={"plan_id": d["plan_id"]})
    assert ok.status_code == 200 and ok.json()["files"] == 2
    assert not client.files["bad"].exists()
    log = client.get("/api/disk/cleanup/log").json()
    assert log["runs"][0]["files"] == 2
    assert log["settings"]["categories"]["borderline"] is False


def test_disk_page_has_the_rules_card(client):
    t = client.get("/disk").text
    for s in ('id="rulesForm"', "PS_DISK_CLEAN_BAD", "/api/disk/cleanup/preview",
              "/api/disk/cleanup/apply", 'id="deleteBtn"'):
        assert s in t, s


def test_settings_are_editable_config_fields():
    from photonscript.scheduler.app import _CONFIG_FIELDS
    names = {f[0] for f in _CONFIG_FIELDS}
    for k in ("disk_clean_bad", "disk_clean_mapping", "disk_clean_test",
              "disk_clean_borderline", "disk_clean_hfr_ratio",
              "disk_clean_fwhm_ratio", "disk_clean_ecc_max",
              "disk_clean_min_age_days", "disk_free_floor_gb", "disk_clean_auto"):
        assert k in names, k
        assert hasattr(PhotonScriptConfig(_env_file=None), k), k


def test_auto_armer_calls_the_floor_check():
    src = (ROOT / "auto_armer.py").read_text(encoding="utf-8")
    assert "before_auto_arm(config, notify)" in src


def test_new_sources_are_ascii_without_em_dashes():
    for p in (ROOT / "disk_cleanup.py", ROOT / "routers" / "disk.py",
              ROOT / "templates" / "disk.html", Path(__file__)):
        assert all(b < 128 for b in p.read_bytes()), p
