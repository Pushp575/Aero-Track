#!/usr/bin/env python3
"""Find the nearest active OpenAQ PM2.5 reference station for each AeroTrack city.

Writes stations/{city_id} in Firestore. The API key is read from the OPENAQ_API_KEY
environment variable and never stored in a file. Paced to stay inside OpenAQ's free
limits (60 requests/minute, 2,000/hour).

    export OPENAQ_API_KEY=$(gcloud secrets versions access latest --secret=openaq-api-key)
    python3 scripts/openaq_discover.py --dry-run
    python3 scripts/openaq_discover.py
"""
import argparse
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

API = "https://api.openaq.org/v3"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "functions", "ingest"))
from cities import CITIES, city_id  # noqa: E402


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def haversine_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def pick_station(results, lat, lon, now, max_age_days=3, max_km=None):
    """Nearest non-mobile location with a recent PM2.5 sensor reported in ug/m3."""
    best = None
    for loc in results:
        if loc.get("isMobile"):
            continue
        last = (loc.get("datetimeLast") or {}).get("utc")
        if not last or now - parse(last) > timedelta(days=max_age_days):
            continue
        sensor = next((s for s in loc.get("sensors", []) if s["parameter"]["name"] == "pm25"), None)
        if not sensor or "g/m" not in (sensor["parameter"].get("units") or ""):
            continue
        c = loc.get("coordinates") or {}
        if c.get("latitude") is None or c.get("longitude") is None:
            continue
        d = haversine_km(lat, lon, c["latitude"], c["longitude"])
        if max_km is not None and d > max_km:
            continue
        if best is None or d < best["distance_km"]:
            best = {"location_id": loc["id"], "location_name": loc.get("name"), "sensor_id": sensor["id"],
                    "distance_km": round(d, 1), "provider": (loc.get("provider") or {}).get("name"),
                    "is_monitor": bool(loc.get("isMonitor")), "lat": c["latitude"], "lon": c["longitude"],
                    "datetime_last": last}
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-km", type=float, default=10,
                    help="ignore stations farther than this from the city centre (default 10)")
    ap.add_argument("--include-low-cost", action="store_true",
                    help="if a city has no reference monitor, fall back to any fixed sensor")
    args = ap.parse_args()
    headers = {"X-API-Key": os.environ["OPENAQ_API_KEY"]}

    def get(params):
        for attempt in range(4):
            r = requests.get(API + "/locations", headers=headers, params=params, timeout=30)
            if r.status_code == 429:
                print("  rate limited, waiting", 30 * (attempt + 1), "s")
                time.sleep(30 * (attempt + 1))
                continue
            r.raise_for_status()
            remaining, reset = r.headers.get("x-ratelimit-remaining"), r.headers.get("x-ratelimit-reset")
            time.sleep(min(int(reset or 60) + 1, 65) if remaining is not None and int(remaining) <= 1 else 1.1)
            return r.json().get("results", [])
        raise RuntimeError("still rate limited, try again later")

    db = None
    if not args.dry_run:
        from google.cloud import firestore
        db = firestore.Client()
    now, found = datetime.now(timezone.utc), 0
    for name, lat, lon in CITIES:
        base = {"coordinates": f"{lat},{lon}", "radius": int(min(args.max_km, 25) * 1000), "limit": 100}
        pick = pick_station(get({**base, "monitor": "true"}), lat, lon, now, max_km=args.max_km)
        if not pick and args.include_low_cost:
            pick = pick_station(get({**base, "monitor": "false"}), lat, lon, now, max_km=args.max_km)
        if pick:
            found += 1
            print(f"{name:<20} {pick['distance_km']:>5} km  {pick['location_name']}  (id {pick['location_id']})")
            if db:
                db.collection("stations").document(city_id(name)).set(
                    {"city_id": city_id(name), "city": name, **pick, "updated_at": now})
        else:
            print(f"{name:<20}  no suitable station within {args.max_km:g} km")
    print(f"\n{found} of {len(CITIES)} cities have a station" + ("  (dry run, nothing written)" if args.dry_run else ""))


if __name__ == "__main__":
    main()
