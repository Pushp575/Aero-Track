#!/usr/bin/env python3
"""One-off backfill of past hourly observations (CAMS analysis via Open-Meteo).

Only fills hours BEFORE the earliest existing observation, so it never overwrites live data.
Forecasts cannot be backfilled, so the accuracy study still relies on live ingestion.

Firestore free quota is 20,000 writes/day and live ingestion uses ~5,600, so keep
days*117 cities*24 under ~12,000 on the same day (3 days = 8,424 writes). Use --dry-run first.

    pip install --user google-cloud-firestore requests
    python3 scripts/backfill.py --days 3 --dry-run
    python3 scripts/backfill.py --days 3
"""
import argparse
import os
import sys
from datetime import datetime, timezone

import requests
from google.cloud import firestore

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "functions", "ingest"))
from cities import CITIES, city_id  # noqa: E402

URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
HOURLY = ["pm2_5", "pm10", "nitrogen_dioxide", "sulphur_dioxide", "carbon_monoxide", "ozone", "us_aqi"]

ap = argparse.ArgumentParser()
ap.add_argument("--days", type=int, default=3)
ap.add_argument("--dry-run", action="store_true")
args = ap.parse_args()

db = firestore.Client()
first = list(db.collection("observations").order_by("ts").limit(1).stream())
cutoff = int(first[0].to_dict()["ts"].timestamp()) if first else int(datetime.now(timezone.utc).timestamp())
print("Backfilling hours before", datetime.fromtimestamp(cutoff, timezone.utc).isoformat())

writes = []
for i in range(0, len(CITIES), 50):
    chunk = CITIES[i:i + 50]
    r = requests.get(URL, timeout=60, params={
        "latitude": ",".join(str(c[1]) for c in chunk), "longitude": ",".join(str(c[2]) for c in chunk),
        "hourly": ",".join(HOURLY), "past_days": args.days, "forecast_days": 1, "timeformat": "unixtime"})
    r.raise_for_status()
    data = r.json()
    data = data if isinstance(data, list) else [data]
    for (name, lat, lon), d in zip(chunk, data):
        h, cid = d["hourly"], city_id(name)
        for idx, t in enumerate(h["time"]):
            if t >= cutoff:
                continue
            ts = datetime.fromtimestamp(t, timezone.utc)
            writes.append((f"{cid}_{ts:%Y%m%dT%H}", {
                "city_id": cid, "city": name, "lat": lat, "lon": lon, "ts": ts,
                "pm2_5": h["pm2_5"][idx], "pm10": h["pm10"][idx],
                "no2": h["nitrogen_dioxide"][idx], "so2": h["sulphur_dioxide"][idx],
                "co": h["carbon_monoxide"][idx], "o3": h["ozone"][idx], "us_aqi": h["us_aqi"][idx],
                "weather": None, "source": "backfill", "ingested_at": firestore.SERVER_TIMESTAMP}))
print(len(writes), "documents to write")
if args.dry_run or not writes:
    sys.exit(0)
for i in range(0, len(writes), 400):
    batch = db.batch()
    for doc_id, data in writes[i:i + 400]:
        batch.set(db.collection("observations").document(doc_id), data)
    batch.commit()
    print("written", min(i + 400, len(writes)))
