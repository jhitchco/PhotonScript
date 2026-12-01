"""'Through the night' chart for the nightly AARO email (Jeremy 2026-11-20; PS-290 in the repo).

One PNG per target and rig: eccentricity (top) and FWHM (bottom) for every
sub of the night, colored by
  kept by QA      green  passed QA on its own
  borderline      amber  rejected, but every failed gate within 10% of its
                         limit, or rejected by QA and accepted by hand
  still rejected  red    the rest
with the QA gate lines, the meridian flip (pier side change) and the moonset.

usage: python -m photonscript.reporting.night_chart 2026-11-19 OUT_DIR --api <scope url>
prints one line per PNG: path <tab> target <tab> rig <tab> kept/borderline/rejected
"""
import argparse, json, os, re, sys, urllib.request
from datetime import datetime
from PIL import Image, ImageDraw, ImageFont

W, H = 1200, 590
L, R, TOP = 70, 20, 104
PH = 180            # panel height
GAP = 56
COL = {"kept": (47, 138, 87), "borderline": (214, 150, 20), "rejected": (194, 65, 58)}
INK, MUTED, GRID, BAND = (22, 24, 29), (93, 99, 112), (217, 220, 227), (231, 236, 246)


def font(sz, bold=False):
    for f in (("segoeuib.ttf" if bold else "segoeui.ttf"), "arial.ttf"):
        try:
            return ImageFont.truetype(f, sz)
        except OSError:
            pass
    return ImageFont.load_default()


def classify(s, ecc_max, fwhm_max):
    if s.get("passed_qa"):
        return "borderline" if s.get("auto_verdict") == "rejected" else "kept"
    parts = [p.strip() for p in re.split(r"[;|]", str(s.get("reason") or "")) if p.strip()]
    if not parts:
        return "rejected"
    e, f = s.get("ecc"), s.get("fwhm_arcsec")
    for p in parts:
        if p.startswith("Eccentricity"):
            if e is None or e > ecc_max * 1.10:
                return "rejected"
        elif p.startswith("FWHM"):
            if f is None or f > fwhm_max * 1.10:
                return "rejected"
        else:                       # any other failed check is not borderline
            return "rejected"
    return "borderline"


def gate(s, key, default):
    for row in (s.get("scorecard") or {}).get("rows") or []:
        if row and row[0] == key and isinstance(row[2], (int, float)):
            return float(row[2])
    return default


def t_of(s):
    return datetime.fromisoformat(s["start_utc"].replace("Z", "+00:00"))


def chart(subs, title, out, moonset=None):
    subs = sorted(subs, key=t_of)
    ecc_max = gate(subs[0], "ecc", 0.65)
    fwhm_max = gate(subs[0], "fwhm", 5.5)
    for s in subs:
        s["_cls"] = classify(s, ecc_max, fwhm_max)
    t0, t1 = t_of(subs[0]), t_of(subs[-1])
    span = max((t1 - t0).total_seconds(), 1800)
    fw = [s["fwhm_arcsec"] for s in subs if s.get("fwhm_arcsec")]
    f_lo = min(min(fw), fwhm_max) * 0.85 if fw else 2
    f_hi = max(max(fw), fwhm_max) * 1.05 if fw else 8
    e_lo, e_hi = 0.25, 0.95

    def x(t):
        return L + (t - t0).total_seconds() / span * (W - L - R)

    def ye(e):
        return TOP + (e_hi - min(max(e, e_lo), e_hi)) / (e_hi - e_lo) * PH

    def yf(f):
        return TOP + PH + GAP + (f_hi - min(max(f, f_lo), f_hi)) / (f_hi - f_lo) * PH

    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    n = {k: sum(s["_cls"] == k for s in subs) for k in COL}
    d.text((L, 14), title, font=font(22, True), fill=INK)
    # legend
    lx = L
    for k, lab in (("kept", f"kept by QA {n['kept']}"),
                   ("borderline", f"borderline {n['borderline']}"),
                   ("rejected", f"still rejected {n['rejected']}")):
        d.ellipse((lx, 52, lx + 11, 63), fill=COL[k])
        d.text((lx + 16, 48), lab, font=font(15), fill=MUTED)
        lx += 16 + d.textlength(lab, font=font(15)) + 26
    # flips (pier side changes)
    prev = None
    for s in subs:
        p = (s.get("pointing") or {}).get("pier")
        if prev and p and p != prev:
            xf = x(t_of(s)) - 4
            for y in range(TOP, TOP + 2 * PH + GAP, 8):
                d.line((xf, y, xf, y + 4), fill=(61, 90, 153), width=2)
            d.text((xf + 4, TOP + 2), "flip", font=font(13), fill=(61, 90, 153))
        prev = p or prev
    if moonset and t0 < moonset < t1:
        xm = x(moonset)
        for y in range(TOP, TOP + 2 * PH + GAP, 8):
            d.line((xm, y, xm, y + 4), fill=MUTED, width=1)
        d.text((xm + 4, TOP + PH + GAP + 2), "moonset", font=font(13), fill=MUTED)
    # panels
    for y0, lab in ((TOP, "Eccentricity (0 round, 1 a line)"),
                    (TOP + PH + GAP, "FWHM (star size, arcsec)")):
        d.rectangle((L, y0, W - R, y0 + PH), outline=GRID)
        d.text((L, y0 - 22), lab, font=font(14, True), fill=INK)
    for v in (0.4, 0.6, 0.8):
        d.text((L - 34, ye(v) - 8), f"{v:.1f}", font=font(13), fill=MUTED)
    step = 1 if f_hi - f_lo < 6 else 2
    v = int(f_lo) + 1
    while v < f_hi:
        d.text((L - 34, yf(v) - 8), f'{v}"', font=font(13), fill=MUTED)
        v += step
    for yv, lab in ((ye(ecc_max), f"gate {ecc_max:g}"), (yf(fwhm_max), f'gate {fwhm_max:g}"')):
        for xx in range(L, W - R, 10):
            d.line((xx, yv, xx + 5, yv), fill=MUTED)
        d.text((W - R - d.textlength(lab, font=font(13)) - 4, yv - 17), lab, font=font(13), fill=MUTED)
    # hour ticks
    h = t0.replace(minute=0, second=0, microsecond=0)
    while h <= t1:
        if h >= t0:
            d.text((x(h) - 18, H - 26), h.strftime("%H:%M"), font=font(13), fill=MUTED)
        h = h.replace(hour=(h.hour + 1) % 24) if h.hour < 23 else h.replace(day=h.day + 1, hour=0)
    for s in subs:
        c = COL[s["_cls"]]
        xx = x(t_of(s))
        if s.get("ecc") is not None:
            yy = ye(s["ecc"]); d.ellipse((xx - 4, yy - 4, xx + 4, yy + 4), fill=c)
        if s.get("fwhm_arcsec"):
            yy = yf(s["fwhm_arcsec"]); d.ellipse((xx - 4, yy - 4, xx + 4, yy + 4), fill=c)
    im.save(out, optimize=True)
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("date"); ap.add_argument("out")
    ap.add_argument("--api", required=True, help="scope base URL (PS_DEPLOY_URL)")
    ap.add_argument("--min-subs", type=int, default=5)
    a = ap.parse_args()
    run = json.load(urllib.request.urlopen(f"{a.api}/api/runs/{a.date}", timeout=120))
    os.makedirs(a.out, exist_ok=True)
    groups = {}
    for s in run.get("subs") or []:
        if s.get("test") or not s.get("start_utc") or str(s.get("target", "")).startswith("Tracking test"):
            continue
        groups.setdefault((s.get("target"), s.get("rig")), []).append(s)
    moonset = None
    try:
        mw = json.load(urllib.request.urlopen(f"{a.api}/api/runs/{a.date}", timeout=60)).get("moon") or {}
        if mw.get("set_utc"):
            moonset = datetime.fromisoformat(mw["set_utc"].replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        pass
    for (tgt, rig), subs in sorted(groups.items(), key=lambda kv: (kv[0][1] != "rc16", kv[0][0] or "")):
        if len(subs) < a.min_subs:
            continue
        rigname = {"rc16": "RC16", "piggyback": "Piggy-600"}.get(rig, rig)
        slug = re.sub(r"[^a-z0-9]+", "_", f"{tgt}_{rig}".lower()).strip("_")
        out = os.path.join(a.out, f"night_{a.date}_{slug}.png")
        n = chart(subs, f"{tgt} · {rigname} · night of {a.date} (times UTC)", out, moonset)
        print(f"{out}\t{tgt}\t{rig}\t{n['kept']}/{n['borderline']}/{n['rejected']}")


if __name__ == "__main__":
    main()
