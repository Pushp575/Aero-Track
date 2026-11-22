"""AeroTrack ingest function (Cloud Run functions, Python).

Triggered hourly by Cloud Scheduler. For every city it stores:
  observations/{city}_{YYYYMMDDTHH}   current-hour air quality + weather
  forecasts/{city}_{YYYYMMDDTHH}      the next-24h forecast issued at that hour
Document IDs are deterministic (UTC hour), so retries overwrite instead of duplicating.
"""
import json
import os
import time
from datetime import datetime, timezone

import functions_framework
import requests
from google.cloud import firestore
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from cities import CITIES, city_id

AQ_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
WX_URL = "https://api.open-meteo.com/v1/forecast"
CHUNK = 50  # locations per Open-Meteo request
AQ_CURRENT = ["pm2_5", "pm10", "nitrogen_dioxide", "sulphur_dioxide",
              "carbon_monoxide", "ozone", "us_aqi"]
AQ_HOURLY = ["pm2_5", "pm10", "us_aqi"]
WX_CURRENT = ["temperature_2m", "relative_humidity_2m", "wind_speed_10m",
              "wind_direction_10m", "pressure_msl", "precipitation"]

db = firestore.Client()
session = requests.Session()
session.mount("https://", HTTPAdapter(max_retries=Retry(
    total=3, backoff_factor=1.5, status_forcelist=(429, 500, 502, 503, 504))))


def log(severity, message, **fields):
    # JSON on stdout is parsed by Cloud Logging into structured entries.
    print(json.dumps({"severity": severity, "message": message, **fields}))


def fetch(url, chunk, params):
    p = {
        "latitude": ",".join(str(c[1]) for c in chunk),
        "longitude": ",".join(str(c[2]) for c in chunk),
        "timeformat": "unixtime",
        **params,
    }
    r = session.get(url, params=p, timeout=30)
    r.raise_for_status()
    data = r.json()
    return data if isinstance(data, list) else [data]


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc)


def hour_key(ts):
    return utc(ts).strftime("%Y%m%dT%H")


def notify_alert(readings):
    """Hand the latest readings to the alert function. Failure never fails the ingest."""
    url = os.environ.get("ALERT_URL")
    if not url or not readings:
        return
    try:
        import google.auth.transport.requests
        import google.oauth2.id_token
        token = google.oauth2.id_token.fetch_id_token(google.auth.transport.requests.Request(), url)
        r = requests.post(url, json={"readings": readings}, timeout=90,
                          headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
    except Exception as e:
        log("WARNING", "alert call failed", error=str(e))


def run_groundtruth():
    """Ask the ground-truth function to pull OpenAQ station data. Never fails the ingest."""
    url = os.environ.get("GROUNDTRUTH_URL")
    if not url:
        return None
    try:
        import google.auth.transport.requests
        import google.oauth2.id_token
        token = google.oauth2.id_token.fetch_id_token(google.auth.transport.requests.Request(), url)
        r = requests.post(url, timeout=250, headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        return r.json()
    except Exception as e:
        log("WARNING", "ground-truth call failed", error=str(e))
        return None


@functions_framework.http
def ingest(request):
    started = time.time()
    writes = []  # (collection, doc_id, data)
    errors = []
    readings = []

    for i in range(0, len(CITIES), CHUNK):
        chunk = CITIES[i:i + CHUNK]
        try:
            aq = fetch(AQ_URL, chunk, {
                "current": ",".join(AQ_CURRENT),
                "hourly": ",".join(AQ_HOURLY),
                "forecast_days": 2,
            })
        except Exception as e:  # air quality is essential: record and move on
            errors.append({"chunk": i, "api": "air-quality", "error": str(e)})
            log("ERROR", "air-quality fetch failed", chunk=i, error=str(e))
            continue
        try:
            wx = fetch(WX_URL, chunk, {"current": ",".join(WX_CURRENT)})
        except Exception as e:  # weather is optional: degrade gracefully
            wx = [None] * len(chunk)
            log("WARNING", "weather fetch failed", chunk=i, error=str(e))

        for (name, lat, lon), a, w in zip(chunk, aq, wx):
            cid = city_id(name)
            cur = a.get("current") or {}
            if "time" not in cur:
                continue
            hour_ts = cur["time"] - cur["time"] % 3600

            weather = None
            if w and w.get("current"):
                wc = w["current"]
                weather = {k: wc.get(k) for k in WX_CURRENT}

            readings.append({"city_id": cid, "city": name, "us_aqi": cur.get("us_aqi"), "ts": hour_ts})
            writes.append(("observations", f"{cid}_{hour_key(hour_ts)}", {
                "city_id": cid, "city": name, "lat": lat, "lon": lon,
                "ts": utc(hour_ts),
                "pm2_5": cur.get("pm2_5"), "pm10": cur.get("pm10"),
                "no2": cur.get("nitrogen_dioxide"), "so2": cur.get("sulphur_dioxide"),
                "co": cur.get("carbon_monoxide"), "o3": cur.get("ozone"),
                "us_aqi": cur.get("us_aqi"),
                "weather": weather,
                "ingested_at": firestore.SERVER_TIMESTAMP,
            }))

            h = a.get("hourly") or {}
            hours = []
            for idx, t in enumerate(h.get("time", [])):
                if hour_ts < t <= hour_ts + 24 * 3600:
                    hours.append({
                        "ts": utc(t),
                        "pm2_5": h["pm2_5"][idx], "pm10": h["pm10"][idx],
                        "us_aqi": h["us_aqi"][idx],
                    })
            writes.append(("forecasts", f"{cid}_{hour_key(hour_ts)}", {
                "city_id": cid, "city": name,
                "issued_at": utc(hour_ts), "hours": hours,
                "ingested_at": firestore.SERVER_TIMESTAMP,
            }))

    # Firestore batches hold at most 500 writes
    for i in range(0, len(writes), 400):
        batch = db.batch()
        for col, doc_id, data in writes[i:i + 400]:
            batch.set(db.collection(col).document(doc_id), data)
        batch.commit()

    notify_alert(readings)
    ground_truth = run_groundtruth()

    summary = {
        "cities": len(CITIES), "documents_written": len(writes),
        "errors": errors, "ground_truth": ground_truth, "seconds": round(time.time() - started, 2),
    }
    log("ERROR" if errors else "INFO", "ingest finished", **summary)
    # non-2xx makes Cloud Scheduler retry; safe because writes are idempotent
    return (json.dumps(summary), 500 if errors else 200,
            {"Content-Type": "application/json"})
