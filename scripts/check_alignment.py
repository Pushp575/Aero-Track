#!/usr/bin/env python3
"""Check that station timestamps line up with forecast hours.

OpenAQ readings and Open-Meteo forecasts might be stamped at the start or the end of an hour.
If so, the truth is shifted by an hour relative to the forecast and every error is inflated.
This script scores the forecast against the station series shifted by -2..+2 hours. The smallest
error should be at shift 0. If it is at +1 or -1, the alignment code needs fixing before any
accuracy figure is quoted. Reads about 8,000 documents; run it once.

    python3 scripts/check_alignment.py
"""
from datetime import datetime, timedelta, timezone

SHIFTS = range(-6, 7)


def hk(dt):
    return dt.strftime("%Y%m%dT%H")


def collect(gt, forecasts, out, max_lead=24):
    """Add |forecast - truth| for every shift, using only hours where truth exists for ALL shifts."""
    for hours in forecasts:
        for i, h in enumerate(hours[:max_lead]):
            p = h.get("pm2_5")
            if p is None:
                continue
            truths = [gt.get(hk(h["ts"] + timedelta(hours=s))) for s in SHIFTS]
            if any(t is None for t in truths):
                continue
            for s, t in zip(SHIFTS, truths):
                out["all"][s].append(abs(p - t))
                if i < 3:
                    out["lead<=3"][s].append(abs(p - t))


def summarise(out):
    return {k: {s: (round(sum(v) / len(v), 2), len(v)) for s, v in d.items() if v} for k, d in out.items()}


def main():
    from google.cloud import firestore
    db = firestore.Client()
    base = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    window = 40
    out = {"all": {s: [] for s in SHIFTS}, "lead<=3": {s: [] for s in SHIFTS}}
    stations = [d.to_dict() for d in db.collection("stations").stream() if (d.to_dict().get("distance_km") or 0) <= 10]
    for st in stations:
        cid = st["city_id"]
        gt = {}
        for s in db.get_all([db.collection("ground_truth").document(f"{cid}_{hk(base - timedelta(hours=k))}")
                             for k in range(window + 3)]):
            if s.exists:
                d = s.to_dict()
                gt[hk(d["ts"])] = d["pm2_5"]
        fcs = [s.to_dict().get("hours", []) for s in db.get_all(
            [db.collection("forecasts").document(f"{cid}_{hk(base - timedelta(hours=k))}") for k in range(1, window)])
            if s.exists]
        collect(gt, fcs, out)
    res = summarise(out)
    for name, rows in res.items():
        print(f"\nForecast PM2.5 vs station, shifted truth ({name}); each row: shift in hours -> MAE (pairs)")
        best = min(rows, key=lambda s: rows[s][0])
        for s in SHIFTS:
            if s in rows:
                print(f"  shift {s:+d}h : MAE {rows[s][0]:>7}  (n={rows[s][1]})" + ("   <-- lowest" if s == best else ""))
    print("\nIf the lowest row is shift +0h, timestamps are aligned. Otherwise tell Claude which shift won.")


if __name__ == "__main__":
    main()
