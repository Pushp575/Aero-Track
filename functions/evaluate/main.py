"""AeroTrack forecast-verification function (daily Cloud Scheduler job).

For every forecast issued in the last EVAL_HOURS, each predicted hour is matched to
the observation that later arrived for the same timestamp. Error is reported per lead
time (1h, 6h, 12h, 24h and overall) for PM2.5 and US AQI as MAE, RMSE and bias.
Writes evaluations/{city_id} and evaluations/_summary (+ a dated snapshot of the summary).
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import functions_framework
from google.cloud import firestore

from cities import CITIES, city_id

WINDOW = int(os.environ.get("EVAL_HOURS", 72))
LEADS = (1, 6, 12, 24)
VARS = ("pm2_5", "us_aqi")
db = firestore.Client()


def hk(dt):
    return dt.strftime("%Y%m%dT%H")


def new_buckets():
    return {b: {v: [] for v in VARS} for b in [*map(str, LEADS), "all"]}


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


def evaluate_city(cid, base):
    obs = {}
    refs = [db.collection("observations").document(f"{cid}_{hk(base - timedelta(hours=k))}")
            for k in range(WINDOW + 1)]
    for s in db.get_all(refs):
        if s.exists:
            d = s.to_dict()
            obs[hk(d["ts"])] = d
    buckets = new_buckets()
    refs = [db.collection("forecasts").document(f"{cid}_{hk(base - timedelta(hours=k))}")
            for k in range(1, WINDOW + 1)]
    for s in db.get_all(refs):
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
    return buckets


@functions_framework.http
def evaluate(request):
    base = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    names = {city_id(n): n for n, _, _ in CITIES}
    with ThreadPoolExecutor(8) as pool:
        results = dict(zip(names, pool.map(lambda c: evaluate_city(c, base), names)))

    total, now = new_buckets(), firestore.SERVER_TIMESTAMP
    batch = db.batch()
    for cid, b in results.items():
        for key in total:
            for v in VARS:
                total[key][v].extend(b[key][v])
        batch.set(db.collection("evaluations").document(cid), {
            "city_id": cid, "city": names[cid], "window_hours": WINDOW,
            "computed_at": now, **summarise(b)})
    summary = {"window_hours": WINDOW, "cities": len(names), "computed_at": now, **summarise(total)}
    batch.set(db.collection("evaluations").document("_summary"), summary)
    batch.set(db.collection("evaluations").document(f"_summary_{base:%Y%m%d}"), summary)
    batch.commit()

    n = len(total["all"]["us_aqi"])
    print(json.dumps({"severity": "INFO", "message": "evaluation finished",
                      "pairs": n, "window_hours": WINDOW}))
    return (json.dumps({"pairs_compared": n, "window_hours": WINDOW}), 200,
            {"Content-Type": "application/json"})
