"""AeroTrack archive function (nightly Cloud Scheduler job).

Exports one UTC day of observations to CSV in Cloud Storage: daily/observations_YYYYMMDD.csv.
Defaults to yesterday; ?date=YYYYMMDD archives a specific day (also useful for today so far).
A lifecycle rule on the bucket moves old files to Nearline and eventually deletes them.
"""
import csv
import io
import json
import os
from datetime import datetime, timedelta, timezone

import functions_framework
from google.cloud import firestore, storage

BUCKET = os.environ["ARCHIVE_BUCKET"]
db = firestore.Client()
bucket = storage.Client().bucket(BUCKET)
COLUMNS = ["city_id", "city", "lat", "lon", "ts_utc", "pm2_5", "pm10", "no2", "so2", "co", "o3", "us_aqi"]
WEATHER = ["temperature_2m", "relative_humidity_2m", "wind_speed_10m", "pressure_msl", "precipitation"]


@functions_framework.http
def archive(request):
    date_s = request.args.get("date")
    if date_s:
        day = datetime.strptime(date_s, "%Y%m%d").replace(tzinfo=timezone.utc)
    else:
        day = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
    q = db.collection("observations").where("ts", ">=", day).where("ts", "<", day + timedelta(days=1))
    rows = []
    for doc in q.stream():
        d = doc.to_dict()
        w = d.get("weather") or {}
        rows.append([d.get("city_id"), d.get("city"), d.get("lat"), d.get("lon"),
                     d["ts"].strftime("%Y-%m-%dT%H:%M:%SZ")]
                    + [d.get(k) for k in COLUMNS[5:]] + [w.get(k) for k in WEATHER])
    rows.sort(key=lambda r: (r[4], r[0]))

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(COLUMNS + WEATHER)
    writer.writerows(rows)
    name = f"daily/observations_{day:%Y%m%d}.csv"
    bucket.blob(name).upload_from_string(buf.getvalue(), content_type="text/csv")

    print(json.dumps({"severity": "INFO", "message": "archive finished", "file": name, "rows": len(rows)}))
    return (json.dumps({"file": name, "rows": len(rows)}), 200, {"Content-Type": "application/json"})
