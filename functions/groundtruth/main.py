"""AeroTrack ground-truth function: hourly PM2.5 from OpenAQ stations.

Called by the ingest function after each run (private, IAM-authenticated). For every station in
stations/{city_id} it reads the location's latest values, keeps the PM2.5 sensor, and stores
ground_truth/{city_id}_{YYYYMMDDTHH} keyed by the hour the station MEASURED, so retries and
repeated reads of the same value are idempotent. Stations shared by several cities are read once.
Paced for OpenAQ's free limits (60 requests/minute, 2,000/hour); stops on HTTP 429.
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone

import functions_framework
import requests
from google.cloud import firestore

API = "https://api.openaq.org/v3"
KEY = os.environ["OPENAQ_API_KEY"]
BUDGET_S = int(os.environ.get("TIME_BUDGET_S", 200))
MAX_AGE_H = int(os.environ.get("MAX_AGE_H", 6))
db = firestore.Client()


def log(severity, message, **fields):
    print(json.dumps({"severity": severity, "message": message, **fields}))


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


@functions_framework.http
def groundtruth(request):
    started, now = time.time(), datetime.now(timezone.utc)
    by_location = {}
    for d in db.collection("stations").stream():
        s = d.to_dict()
        by_location.setdefault(s["location_id"], []).append(s)

    written, stale, errors, skipped = 0, 0, [], 0
    batch = db.batch()
    session = requests.Session()
    session.headers["X-API-Key"] = KEY
    for loc_id, cities in by_location.items():
        if time.time() - started > BUDGET_S:
            skipped += 1
            continue
        try:
            r = session.get(f"{API}/locations/{loc_id}/latest", params={"limit": 100}, timeout=30)
            if r.status_code == 429:
                log("WARNING", "OpenAQ rate limit reached, stopping early")
                skipped += 1
                break
            r.raise_for_status()
            remaining, reset = r.headers.get("x-ratelimit-remaining"), r.headers.get("x-ratelimit-reset")
            time.sleep(min(int(reset or 60) + 1, 65) if remaining is not None and int(remaining) <= 1 else 1.1)
            latest = {x["sensorsId"]: x for x in r.json().get("results", [])}
        except Exception as e:
            errors.append({"location": loc_id, "error": str(e)})
            continue
        for s in cities:
            x = latest.get(s["sensor_id"])
            if not x or x.get("value") is None or x["value"] < 0:
                continue
            measured = parse(x["datetime"]["utc"])
            if now - measured > timedelta(hours=MAX_AGE_H):
                stale += 1
                continue
            hour = measured.replace(minute=0, second=0, microsecond=0)
            batch.set(db.collection("ground_truth").document(f"{s['city_id']}_{hour:%Y%m%dT%H}"), {
                "city_id": s["city_id"], "location_id": loc_id, "sensor_id": s["sensor_id"],
                "ts": hour, "measured_at": measured, "pm2_5": x["value"],
                "source": "OpenAQ", "ingested_at": firestore.SERVER_TIMESTAMP})
            written += 1
    if written:
        batch.commit()
    summary = {"stations": len(by_location), "written": written, "stale": stale,
               "skipped": skipped, "errors": errors[:5], "seconds": round(time.time() - started, 1)}
    log("ERROR" if errors and not written else "INFO", "ground truth finished", **summary)
    return json.dumps(summary), 200, {"Content-Type": "application/json"}
