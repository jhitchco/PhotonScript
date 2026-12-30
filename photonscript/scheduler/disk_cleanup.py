"""PS-308: Disk tab cleanup. Delete rejected lights by saved rules.

The Disk tab scan (disk_usage.py) stays read only. This module turns its
cached file list into a cleanup plan and, on an explicit apply, deletes it.

Which files a plan may hold (every rule must pass):

- the scan classed the file REJECTED and found every hardlink of it
  (no link outside the scanned folders);
- every link sits in a capture folder (image_watch_dir or
  piggyback_image_watch_dir). A link in the Library, the archive or the
  share would make Syncthing mirror the delete to the desktop, so such a
  file is never planned;
- its night is older than disk_clean_min_age_days and is not tonight;
- its last record in the night's subs log is still rejected (a sub
  accepted since the scan drops out) and no integration ledger used it;
- its category is enabled.

Categories, from the record's compact scorecard (rows [id, value, limit,
status]) or, for records written before the scorecard, its reason text:

  bad         missed a gate by a clear margin: HFR or HFR-vs-median over
              disk_clean_hfr_ratio x its limit, FWHM over
              disk_clean_fwhm_ratio x its limit, eccentricity over
              disk_clean_ecc_max, or a hard failure (exposed through an
              RC16 move, off target, roof, doubled stars, star count, sky at
              the bias floor, guide star not a star, focuser at zero, or a
              person rejected it)
  borderline  every other reject (near a gate; could be let back in later)
  mapping     pointing-model (TPoint) mapping frames
  test        tracking / optics / focus test frames (diagnostic evidence)

apply(plan_id) recomputes the plan and refuses when it no longer matches
the previewed one, checks each link's size before removing it, writes one
line per file to <data_dir>/disk_cleanup_log.jsonl and starts a rescan.

before_auto_arm() runs ahead of each auto-arm: under disk_free_floor_gb it
pushes one alert per night and, with disk_clean_auto on, applies the saved
rules first.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

LOG_FILE = "disk_cleanup_log.jsonl"
BAD, BORDERLINE, MAPPING, TEST = "bad", "borderline", "mapping", "test"
CATEGORIES = (BAD, BORDERLINE, MAPPING, TEST)
CATEGORY_SETTING = {BAD: "disk_clean_bad", BORDERLINE: "disk_clean_borderline",
                    MAPPING: "disk_clean_mapping", TEST: "disk_clean_test"}
# failed checks that make a frame clearly bad whatever the margin
HARD_FAILS = {"slew_straddle", "pointing", "roof", "tracking_jump", "stars",
              "bg_floor", "guide_lock", "focuser_zero", "manual"}
# reason text of records written before the scorecard that means a hard fail
_HARD_TEXT = re.compile(
    r"rc16 move|\bslew|bias floor|hot pixels|second (star|set)|doubled|"
    r"tracking jump|off target|no target|roof|unsafe|parked|only \d+ stars|"
    r"stars detected|non-star|focuser.*zero", re.I)
_GT = re.compile(r"(-?\d+(?:\.\d+)?)\s*(?:px|\"|')?\s*>\s*(-?\d+(?:\.\d+)?)")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
AUTO_RESCAN_AGE_S = 12 * 3600
PREVIEW_FILES = 200

_apply_lock = threading.Lock()
_alerted: dict = {}          # data_dir -> night already alerted


class NoScan(RuntimeError):
    """No Disk tab scan is cached yet."""


class StalePlan(RuntimeError):
    """The files changed since the preview: preview again."""


# --- settings ----------------------------------------------------------------

def settings(config) -> dict:
    g = lambda k, d: getattr(config, k, d)  # noqa: E731
    return {
        "categories": {c: bool(g(CATEGORY_SETTING[c], c in (BAD, MAPPING)))
                       for c in CATEGORIES},
        "hfr_ratio": float(g("disk_clean_hfr_ratio", 1.5) or 1.5),
        "fwhm_ratio": float(g("disk_clean_fwhm_ratio", 1.3) or 1.3),
        "ecc_max": float(g("disk_clean_ecc_max", 0.75) or 0.75),
        "min_age_days": int(g("disk_clean_min_age_days", 3) or 0),
        "free_floor_gb": float(g("disk_free_floor_gb", 25) or 0),
        "auto": bool(g("disk_clean_auto", False)),
    }


# --- classification ----------------------------------------------------------

def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _fails(rec: dict) -> list[tuple[str, Optional[float], Optional[float]]]:
    """(check id, value, limit) of every failed check: the compact
    scorecard's fail rows, else the reason text parsed (value > limit)."""
    rows = (rec.get("scorecard") or {}).get("rows") or []
    out = [(str(r[0]), _num(r[1]), _num(r[2])) for r in rows
           if isinstance(r, (list, tuple)) and len(r) >= 4 and r[3] == "fail"]
    if out:
        return out
    from photonscript.scheduler.sub_index import legacy_reason_codes
    for part in (p.strip() for p in str(rec.get("reason") or "").split(";")):
        if not part:
            continue
        code = (legacy_reason_codes(part) or ["other"])[0]
        if code == "other" and _HARD_TEXT.search(part):
            code = "hard_text"
        m = _GT.search(part)
        out.append((code, _num(m.group(1)) if m else None,
                    _num(m.group(2)) if m else None))
    return out


def classify(rec: dict, s: dict) -> tuple[str, list[str]]:
    """(category, reasons) of one rejected record under the settings s."""
    from photonscript.shared.qa_rules import (is_calibration_run_record,
                                              is_test_record)
    name = f"{rec.get('target') or ''} {rec.get('file') or ''}".lower()
    if is_calibration_run_record(rec) or "tpoint" in name:
        return MAPPING, ["pointing-model mapping frame"]
    if is_test_record(rec):
        return TEST, ["test frame"]
    if rec.get("manual_qa") or str(rec.get("reason") or "").lower().startswith(
            "rejected manually"):
        return BAD, ["rejected by a person"]
    bad, other = [], []
    for cid, val, lim in _fails(rec):
        if cid in HARD_FAILS or cid == "hard_text":
            bad.append(cid if cid != "hard_text" else "hard failure")
        elif cid in ("ecc", "ecc_bin") and val is not None and val > s["ecc_max"]:
            bad.append(f"{cid} {val:.2f} > {s['ecc_max']:.2f}")
        elif (cid in ("hfr", "hfr_rel") and val is not None and lim
              and val > s["hfr_ratio"] * lim):
            bad.append(f"{cid} {val / lim:.1f}x its limit")
        elif (cid == "fwhm" and val is not None and lim
              and val > s["fwhm_ratio"] * lim):
            bad.append(f"fwhm {val / lim:.1f}x its limit")
        else:
            other.append(cid)
    if bad:
        return BAD, bad
    return BORDERLINE, other or ["near a gate"]


# --- plan --------------------------------------------------------------------

def _norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p))).rstrip("\\/")


def _capture_roots(config) -> list[str]:
    out = []
    for k in ("image_watch_dir", "piggyback_image_watch_dir"):
        v = str(getattr(config, k, "") or "").strip()
        if v:
            out.append(_norm(v) + os.sep)
    return out


def _under(path: str, roots: list[str]) -> bool:
    n = _norm(path)
    return any(n.startswith(r) for r in roots)


def _records(config, night: str, cache: dict) -> dict:
    """Last record per file of one night: by normalized abs path and by
    (rig, basename)."""
    hit = cache.get(night)
    if hit is not None:
        return hit
    from photonscript.scheduler.runs import _load_subs
    by = {}
    for rec in _load_subs(config, night):
        rig = rec.get("rig") or "rc16"
        if rec.get("abs_path"):
            by[_norm(rec["abs_path"])] = rec
        name = Path(str(rec.get("file") or rec.get("abs_path") or "")
                    .replace("\\", "/")).name
        if name:
            by[(rig, name)] = rec
    cache[night] = by
    return by


def _tonight(config) -> str:
    try:
        from photonscript.scheduler.tonight_pause import current_night
        try:
            from photonscript.scheduler.app import get_armer
            armer = get_armer()
        except Exception:  # noqa: BLE001 - no app (CLI, tests)
            armer = None
        return current_night(config, armer)
    except Exception:  # noqa: BLE001
        return datetime.now().strftime("%Y-%m-%d")


def plan(config, now: Optional[datetime] = None,
         s: Optional[dict] = None) -> dict:
    """The cleanup plan under the saved (or given) settings. Raises NoScan
    when the Disk tab has never scanned."""
    from photonscript.scheduler import disk_usage as du
    hit = du.cached(config, with_files=True)
    if hit is None:
        raise NoScan("no disk scan yet: open the Disk tab and let it scan")
    summary, files = hit
    s = s or settings(config)
    now = now or datetime.now()
    tonight = _tonight(config)
    cutoff = (now - timedelta(days=s["min_age_days"])).strftime("%Y-%m-%d")
    roots = _capture_roots(config)
    used = du._ledger_files(config) or set()
    cache: dict = {}
    sel, skipped, skipped_bytes = [], {}, {}

    for f in files.get("inodes") or []:
        if f.get("c") != du.REJECTED:
            continue
        size = int(f.get("s") or 0)

        def skip(why: str, size: int = size) -> None:
            skipped[why] = skipped.get(why, 0) + 1
            skipped_bytes[why] = skipped_bytes.get(why, 0) + size

        paths = list(f.get("p") or [])
        night, rig = str(f.get("n") or ""), str(f.get("r") or "rc16")
        if not paths:
            continue
        if f.get("e"):
            skip("a link outside the scanned folders")
            continue
        if not roots or not all(_under(p, roots) for p in paths):
            skip("linked from the Library or share (would sync to the desktop)")
            continue
        if not _DATE.match(night):
            skip("no night date")
            continue
        if night == tonight or night >= cutoff:
            skip("tonight or newer than the minimum age")
            continue
        recs = _records(config, night, cache)
        rec = next((recs[_norm(p)] for p in paths if _norm(p) in recs), None)
        if rec is None:
            rec = recs.get((rig, Path(paths[0]).name))
        if rec is None:
            skip("no record in the night's subs log")
            continue
        if rec.get("passed_qa"):
            skip("accepted since the scan")
            continue
        if Path(paths[0]).name in used:
            skip("used by an integration")
            continue
        cat, why = classify(rec, s)
        if not s["categories"].get(cat):
            skip(f"{cat} (category off)")
            continue
        sel.append({"paths": sorted(paths), "bytes": size,
                    "night": night, "rig": rig, "category": cat,
                    "reasons": why, "target": rec.get("target") or ""})
    sel.sort(key=lambda x: (x["night"], x["paths"][0]))
    h = hashlib.sha1()
    for x in sel:
        h.update(("|".join(x["paths"]) + f"#{x['bytes']}\n").encode("utf-8"))
    by_cat, by_reason, by_night = {}, {}, {}
    for x in sel:
        c = by_cat.setdefault(x["category"], {"files": 0, "bytes": 0})
        c["files"] += 1
        c["bytes"] += x["bytes"]
        for r in x["reasons"]:
            key = re.sub(r"[\d.]+x its limit|\d\.\d+ > \d\.\d+", "", r).strip()
            by_reason[key] = by_reason.get(key, 0) + 1
        n = by_night.setdefault((x["night"], x["rig"]),
                                {"night": x["night"], "rig": x["rig"],
                                 "files": 0, "bytes": 0})
        n["files"] += 1
        n["bytes"] += x["bytes"]
    return {
        "plan_id": h.hexdigest()[:16] if sel else "",
        "files": len(sel), "bytes": sum(x["bytes"] for x in sel),
        "by_category": by_cat,
        "by_reason": dict(sorted(by_reason.items(), key=lambda kv: -kv[1])),
        "by_night": sorted(by_night.values(),
                           key=lambda r: (r["night"], r["rig"]), reverse=True),
        "skipped": skipped, "skipped_bytes": skipped_bytes, "settings": s, "tonight": tonight,
        "min_night_excluded": cutoff, "scanned_at": summary.get("scanned_at"),
        "items": sel,
    }


def preview(config, now: Optional[datetime] = None) -> dict:
    """The plan for the Disk tab: totals plus the first files."""
    p = plan(config, now)
    out = {k: v for k, v in p.items() if k != "items"}
    out["sample"] = p["items"][:PREVIEW_FILES]
    return out


def plan_paths(config, now: Optional[datetime] = None) -> list[str]:
    return [path for x in plan(config, now)["items"] for path in x["paths"]]


# --- apply -------------------------------------------------------------------

def _free_bytes(config) -> Optional[int]:
    base = str(getattr(config, "image_watch_dir", "") or "") or str(config.data_dir)
    anchor = Path(base).anchor or base
    try:
        return shutil.disk_usage(anchor if os.path.exists(anchor) else
                                 str(config.data_dir)).free
    except OSError:
        return None


def _log(config, rows: list[dict]) -> None:
    p = Path(str(config.data_dir)) / LOG_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=True) + "\n")


def _drop_from_cache(config, gone: set) -> None:
    """Take the deleted files out of the cached scan so the next preview
    does not list them before the rescan lands."""
    from photonscript.scheduler import disk_usage as du
    hit = du.cached(config, with_files=True)
    if hit is None:
        return
    summary, files = hit
    files = dict(files)
    files["inodes"] = [f for f in files.get("inodes") or []
                       if not (set(f.get("p") or []) & gone)]
    try:
        du.save(config, summary, files)
    except OSError as e:
        logger.warning("disk cleanup: cache not updated: %s", e)


def apply(config, plan_id: str, by: str = "manual",
          now: Optional[datetime] = None, rescan: bool = True) -> dict:
    """Delete the previewed plan. StalePlan when the plan changed."""
    if not plan_id:
        raise StalePlan("nothing to delete: preview first")
    if not _apply_lock.acquire(blocking=False):
        raise StalePlan("a cleanup is already running")
    try:
        p = plan(config, now)
        if p["plan_id"] != plan_id:
            raise StalePlan("the files changed since the preview: preview again")
        free0 = _free_bytes(config)
        t = (now or datetime.now()).isoformat(timespec="seconds")
        done, errors, gone, rows = 0, [], set(), []
        freed = 0
        for x in p["items"]:
            ok = True
            for path in x["paths"]:
                try:
                    st = os.stat(path)
                    if x["bytes"] and st.st_size != x["bytes"]:
                        raise OSError(f"size {st.st_size} != {x['bytes']}")
                    os.remove(path)
                    gone.add(path)
                except FileNotFoundError:
                    gone.add(path)
                except OSError as e:
                    ok = False
                    errors.append(f"{path}: {e}")
            if ok:
                done += 1
                freed += x["bytes"]
            rows.append({"t": t, "by": by, "ok": ok, "night": x["night"],
                         "rig": x["rig"], "category": x["category"],
                         "reasons": x["reasons"], "bytes": x["bytes"],
                         "target": x["target"], "paths": x["paths"]})
        _log(config, rows)
        _drop_from_cache(config, gone)
        if rescan:
            try:
                from photonscript.scheduler import disk_usage as du
                du.refresh_bg(config)
            except Exception as e:  # noqa: BLE001
                logger.warning("disk cleanup: rescan not started: %s", e)
        free1 = _free_bytes(config)
        logger.info("disk cleanup (%s): %d of %d files, %.1f GB, %d errors",
                    by, done, p["files"], freed / 1e9, len(errors))
        return {"ok": not errors, "by": by, "files": done,
                "planned": p["files"], "bytes": freed,
                "errors": errors[:50], "error_count": len(errors),
                "free_before": free0, "free_after": free1,
                "by_category": p["by_category"]}
    finally:
        _apply_lock.release()


def log_tail(config, limit: int = 50) -> list[dict]:
    """The newest cleanups, one row per run (newest first)."""
    p = Path(str(config.data_dir)) / LOG_FILE
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    runs: dict = {}
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        k = (r.get("t"), r.get("by"))
        g = runs.setdefault(k, {"t": r.get("t"), "by": r.get("by"),
                                "files": 0, "bytes": 0, "failed": 0,
                                "categories": {}})
        if r.get("ok"):
            g["files"] += 1
            g["bytes"] += int(r.get("bytes") or 0)
        else:
            g["failed"] += 1
        c = r.get("category") or "?"
        g["categories"][c] = g["categories"].get(c, 0) + 1
    out = sorted(runs.values(), key=lambda g: str(g["t"]), reverse=True)
    return out[:max(1, int(limit))]


# --- free-space floor before an auto-arm -------------------------------------

def _night_key(config) -> str:
    try:
        from photonscript.shared.phd2_store import night_of
        return night_of(config)
    except Exception:  # noqa: BLE001
        return datetime.now().strftime("%Y-%m-%d")


def floor_check(config, now: Optional[datetime] = None) -> dict:
    """Blocking body of before_auto_arm: below the floor, apply the saved
    rules when disk_clean_auto is on. Returns what happened (no push)."""
    s = settings(config)
    free = _free_bytes(config)
    out = {"floor_gb": s["free_floor_gb"], "free_gb": None if free is None
           else round(free / 1e9, 1), "below": False, "auto": s["auto"],
           "cleaned": None}
    if free is None or s["free_floor_gb"] <= 0 or free / 1e9 >= s["free_floor_gb"]:
        return out
    out["below"] = True
    if not s["auto"]:
        return out
    from photonscript.scheduler import disk_usage as du
    summ = du.cached(config)
    age = time.time() - float((summ or {}).get("scanned_ts") or 0)
    if summ is None or age > AUTO_RESCAN_AGE_S:
        du.refresh(config)
    try:
        p = plan(config, now)
        if p["files"]:
            out["cleaned"] = apply(config, p["plan_id"], by="auto", now=now)
        else:
            out["cleaned"] = {"files": 0, "bytes": 0}
    except (NoScan, StalePlan) as e:
        out["error"] = str(e)
    free = _free_bytes(config)
    out["free_after_gb"] = None if free is None else round(free / 1e9, 1)
    return out


async def before_auto_arm(config, notify) -> Optional[dict]:
    """Run ahead of an auto-arm. One push per night when the image drive is
    under disk_free_floor_gb (and what auto cleanup freed). Never raises."""
    import asyncio
    try:
        r = await asyncio.to_thread(floor_check, config)
    except Exception as e:  # noqa: BLE001
        logger.warning("disk floor check failed: %s", e)
        return None
    if not r.get("below"):
        return r
    night = _night_key(config)
    key = _norm(config.data_dir)
    cleaned = r.get("cleaned")
    if _alerted.get(key) == night and not (cleaned and cleaned.get("files")):
        return r
    _alerted[key] = night
    if cleaned and cleaned.get("files"):
        msg = (f"Image drive was under the {r['floor_gb']:g} GB floor "
               f"({r['free_gb']} GB free). Auto cleanup deleted "
               f"{cleaned['files']} rejected subs ({cleaned['bytes'] / 1e9:.1f} GB); "
               f"now {r.get('free_after_gb')} GB free.")
    elif r.get("auto"):
        msg = (f"Image drive has {r['free_gb']} GB free, under the "
               f"{r['floor_gb']:g} GB floor, and the cleanup rules found nothing "
               f"to delete{': ' + r['error'] if r.get('error') else ''}. "
               "Free space by hand (Disk tab).")
    else:
        msg = (f"Image drive has {r['free_gb']} GB free, under the "
               f"{r['floor_gb']:g} GB floor. Open the Disk tab: Preview, then "
               "Delete (auto cleanup is off).")
    try:
        await notify(config, msg, title="PhotonScript disk space", priority=1,
                     kind="act")
    except Exception as e:  # noqa: BLE001
        logger.warning("disk floor push failed: %s", e)
    return r


__all__ = ["settings", "classify", "plan", "preview", "plan_paths", "apply",
           "log_tail", "floor_check", "before_auto_arm", "NoScan", "StalePlan",
           "BAD", "BORDERLINE", "MAPPING", "TEST"]
