#!/usr/bin/env python3
"""Find the nearest OpenAQ PM2.5 reference station that is actually reporting, for each city.

Writes stations/{city_id} in Firestore (and deletes the entry for cities that no longer qualify).
A location's own `datetimeLast` also counts other pollutants, so it can hide a dead PM2.5 sensor;
this script therefore confirms the PM2.5 SENSOR's latest value is recent via /locations/{id}/latest.
The API key is read from OPENAQ_API_KEY and is never stored in a file. Paced for OpenAQ's free
limits (60 requests/minute, 2,000/hour); expect about 5 to 8 minutes.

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


def rank_stations(results, lat, lon, now, max_age_days=3, max_km=None):
    """Fixed locations with a PM2.5 sensor in ug/m3, nearest first."""
    out = []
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
        out.append({"location_id": loc["id"], "location_name": loc.get("name"), "sensor_id": sensor["id"],
                    "distance_km": round(d, 1), "provider": (loc.get("provider") or {}).get("name"),
                    "is_monitor": bool(loc.get("isMonitor")), "lat": c["latitude"], "lon": c["longitude"],
                    "datetime_last": last})
    return sorted(out, key=lambda c: c["distance_km"])


def pick_station(results, lat, lon, now, max_age_days=3, max_km=None):
    ranked = rank_stations(results, lat, lon, now, max_age_days, max_km)
    return ranked[0] if ranked else None


def choose_active(candidates, sensor_time, now, max_age_days, limit=6):
    """First candidate whose PM2.5 sensor itself has a recent value."""
    for c in candidates[:limit]:
        t = sensor_time(c["location_id"], c["sensor_id"])
        if t is not None and now - t <= timedelta(days=max_age_days):
            return {**c, "datetime_last": t.isoformat()}
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-km", type=float, default=10, help="ignore stations farther than this (default 10)")
    ap.add_argument("--max-age-days", type=float, default=1,
                    help="PM2.5 sensor must have reported within this many days (default 1)")
    ap.add_argument("--include-low-cost", action="store_true",
                    help="if a city has no reference monitor, fall back to any fixed sensor")
    args = ap.parse_args()
    headers = {"X-API-Key": os.environ["OPENAQ_API_KEY"]}

    def get(path, params):
        for attempt in range(4):
            r = requests.get(API + path, headers=headers, params=params, timeout=30)
            if r.status_code == 429:
                print("  rate limited, waiting", 30 * (attempt + 1), "s")
                time.sleep(30 * (attempt + 1))
                continue
            r.raise_for_status()
            remaining, reset = r.headers.get("x-ratelimit-remaining"), r.headers.get("x-ratelimit-reset")
            time.sleep(min(int(reset or 60) + 1, 65) if remaining is not None and int(remaining) <= 1 else 1.1)
            return r.json().get("results", [])
        raise RuntimeError("still rate limited, try again later")

    latest_cache = {}

    def sensor_time(loc_id, sensor_id):
        if loc_id not in latest_cache:
            latest_cache[loc_id] = {x["sensorsId"]: x for x in get(f"/locations/{loc_id}/latest", {"limit": 100})}
        x = latest_cache[loc_id].get(sensor_id)
        if not x or x.get("value") is None:
            return None
        return parse(x["datetime"]["utc"])

    db = None
    if not args.dry_run:
        from google.cloud import firestore
        db = firestore.Client()
    now, found = datetime.now(timezone.utc), 0
    for name, lat, lon in CITIES:
        base = {"coordinates": f"{lat},{lon}", "radius": int(min(args.max_km, 25) * 1000), "limit": 100}
        pick = choose_active(rank_stations(get("/locations", {**base, "monitor": "true"}), lat, lon, now,
                                           max_age_days=3, max_km=args.max_km),
                             sensor_time, now, args.max_age_days)
        if not pick and args.include_low_cost:
            pick = choose_active(rank_stations(get("/locations", {**base, "monitor": "false"}), lat, lon, now,
                                               max_age_days=3, max_km=args.max_km),
                                 sensor_time, now, args.max_age_days)
        if pick:
            found += 1
            print(f"{name:<20} {pick['distance_km']:>5} km  {pick['location_name']}  (id {pick['location_id']})")
            if db:
                db.collection("stations").document(city_id(name)).set(
                    {"city_id": city_id(name), "city": name, **pick, "updated_at": now})
        else:
            print(f"{name:<20}  no active PM2.5 station within {args.max_km:g} km")
            if db:  # drop a previously saved station that no longer qualifies
                db.collection("stations").document(city_id(name)).delete()
    print(f"\n{found} of {len(CITIES)} cities have a station" + ("  (dry run, nothing written)" if args.dry_run else ""))


if __name__ == "__main__":
    main()
