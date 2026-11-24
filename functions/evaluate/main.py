"""AeroTrack forecast-verification function (daily Cloud Scheduler job).

Two views of forecast error, per city:
 1. vs the model's own later analysis (observations): can be ~0 by construction, kept for transparency.
 2. vs OpenAQ ground stations (ground_truth): the independent test. PM2.5 forecast error is reported per
    lead time (1h, 6h, 12h, 24h, all) next to a persistence baseline (assume PM2.5 stays at its value
    at the hour the forecast was issued), computed on exactly the same pairs.
Writes evaluations/{city_id}, evaluations/_summary and a dated summary snapshot.
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import functions_framework
from google.cloud import firestore

from cities import CITIES, city_id

WINDOW = int(os.environ.get("EVAL_HOURS", 72))
MAX_STATION_KM = float(os.environ.get("MAX_STATION_KM", 10))
LEADS = (1, 6, 12, 24)
VARS = ("pm2_5", "us_aqi")
KEYS = [*map(str, LEADS), "all"]
SHIFTS = (-3, -2, -1, 0, 1, 2, 3)
db = firestore.Client()


def hk(dt):
    return dt.strftime("%Y%m%dT%H")


def new_buckets():
    return {b: {v: [] for v in VARS} for b in KEYS}


def new_station_buckets():
    return {b: {"forecast": [], "persistence": []} for b in KEYS}


def stats(pairs):
    n = len(pairs)
    if not n:
        return None
    d = [p - a for p, a in pairs]
    return {"n": n, "mae": round(sum(abs(x) for x in d) / n, 2),
            "rmse": round((sum(x * x for x in d) / n) ** 0.5, 2),
            "bias": round(sum(d) / n, 2)}


def summarise(buckets):
    return {b: {v: stats(buckets[b][v]) for v in VARS} for b in buckets}


def summarise_station(buckets):
    return {b: {k: stats(v) for k, v in buckets[b].items()} for b in buckets}


def forecast_refs(cid, base):
    return [db.collection("forecasts").document(f"{cid}_{hk(base - timedelta(hours=k))}")
            for k in range(1, WINDOW + 1)]


def evaluate_city(cid, base):
    obs = {}
    refs = [db.collection("observations").document(f"{cid}_{hk(base - timedelta(hours=k))}")
            for k in range(WINDOW + 1)]
    for s in db.get_all(refs):
        if s.exists:
            d = s.to_dict()
            obs[hk(d["ts"])] = d
    buckets = new_buckets()
    for s in db.get_all(forecast_refs(cid, base)):
        if not s.exists:
            continue
        for i, h in enumerate(s.to_dict().get("hours", [])):
            o = obs.get(hk(h["ts"]))
            if not o:
                continue
            lead = str(i + 1)
            for v in VARS:
                p, a = h.get(v), o.get(v)
                if p is None or a is None:
                    continue
                buckets["all"][v].append((p, a))
                if lead in buckets:
                    buckets[lead][v].append((p, a))
    return buckets, obs


def evaluate_station(cid, base, obs):
    gt = {}
    refs = [db.collection("ground_truth").document(f"{cid}_{hk(base - timedelta(hours=k))}")
            for k in range(WINDOW + 1)]
    for s in db.get_all(refs):
        if s.exists:
            d = s.to_dict()
            gt[hk(d["ts"])] = d["pm2_5"]
    buckets = new_station_buckets()
    analysis = {sh: [] for sh in SHIFTS}
    if not gt:
        return buckets, analysis
    # The model's own analysis (observations) against the station, with the station series shifted
    # by -3..+3 h. Station coverage is sparse, so each shift uses every pair that exists for it
    # (requiring truth at all shifts at once left only a few dozen pairs).
    for o in obs.values():
        a, t = o.get("pm2_5"), o["ts"]
        if a is None:
            continue
        for sh in SHIFTS:
            x = gt.get(hk(t + timedelta(hours=sh)))
            if x is not None:
                analysis[sh].append((a, x))
    for s in db.get_all(forecast_refs(cid, base)):
        if not s.exists:
            continue
        start_val = gt.get(s.id.rsplit("_", 1)[1])  # station value when the forecast was issued
        if start_val is None:
            continue  # persistence needs it, and both methods must be scored on the same pairs
        for i, h in enumerate(s.to_dict().get("hours", [])):
            actual, pred = gt.get(hk(h["ts"])), h.get("pm2_5")
            if actual is None or pred is None:
                continue
            for key in ("all", str(i + 1)):
                if key in buckets:
                    buckets[key]["forecast"].append((pred, actual))
                    buckets[key]["persistence"].append((start_val, actual))
    return buckets, analysis


@functions_framework.http
def evaluate(request):
    base = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    names = {city_id(n): n for n, _, _ in CITIES}
    stations = {d.id: d.to_dict() for d in db.collection("stations").stream()
                if d.id in names and (d.to_dict().get("distance_km") or 0) <= MAX_STATION_KM}
    with ThreadPoolExecutor(8) as pool:
        raw = dict(zip(names, pool.map(lambda c: evaluate_city(c, base), names)))
        results = {c: r[0] for c, r in raw.items()}
        obs_by_city = {c: r[1] for c, r in raw.items()}
        st_results = dict(zip(stations, pool.map(lambda c: evaluate_station(c, base, obs_by_city[c]), stations)))

    total, total_st, st_used, now = new_buckets(), new_station_buckets(), 0, firestore.SERVER_TIMESTAMP
    total_an = {sh: [] for sh in SHIFTS}
    batch = db.batch()
    for cid, b in results.items():
        for key in total:
            for v in VARS:
                total[key][v].extend(b[key][v])
        doc = {"city_id": cid, "city": names[cid], "window_hours": WINDOW, "computed_at": now, **summarise(b)}
        st, an = st_results.get(cid, (None, None))
        if st and st["all"]["forecast"]:
            st_used += 1
            for sh in SHIFTS:
                total_an[sh].extend(an[sh])
            for key in total_st:
                for k in ("forecast", "persistence"):
                    total_st[key][k].extend(st[key][k])
            meta = stations[cid]
            doc["vs_stations"] = {
                "station": {"name": meta.get("location_name"), "distance_km": meta.get("distance_km"),
                            "location_id": meta.get("location_id")},
                "leads": summarise_station(st),
                "analysis": {str(sh): stats(an[sh]) for sh in SHIFTS}}
        batch.set(db.collection("evaluations").document(cid), doc)
    summary = {"window_hours": WINDOW, "cities": len(names), "computed_at": now, **summarise(total)}
    if st_used:
        summary["vs_stations"] = {"stations_used": st_used, "leads": summarise_station(total_st),
                                  "analysis": {str(sh): stats(total_an[sh]) for sh in SHIFTS}}
    batch.set(db.collection("evaluations").document("_summary"), summary)
    batch.set(db.collection("evaluations").document(f"_summary_{base:%Y%m%d}"), summary)
    batch.commit()

    out = {"model_pairs": len(total["all"]["us_aqi"]), "stations_scored": st_used,
           "station_pairs": len(total_st["all"]["forecast"]), "window_hours": WINDOW}
    print(json.dumps({"severity": "INFO", "message": "evaluation finished", **out}))
    return json.dumps(out), 200, {"Content-Type": "application/json"}
