"""AeroTrack read-only query API (Cloud Run functions, Python).

Routes (also reachable as /api/... through Firebase Hosting rewrites):
  /cities                 list of tracked cities
  /latest?city=delhi      newest observation
  /history?city=&hours=72 hourly observations
  /forecast?city=         newest stored 24 h forecast
  /accuracy?city=         forecast-error metrics written by the evaluate function
  /map                    latest AQI for every city (heat-map)
  /alerts                 cities currently in ALERT state
  /status                 data freshness and the latest forecast-verification summary
  /admin/datasets, /admin/dataset?file=   CSV archive; require a Firebase sign-in token from an
                          account listed in ADMIN_EMAILS (never cached, never public)
Uses direct document gets by deterministic ID, so no composite indexes are needed.
"""
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import functions_framework
from google.cloud import firestore

from cities import CITIES, city_id

db = firestore.Client()
NAMES = {city_id(c[0]): c for c in CITIES}
CACHE = {}
BUCKET = os.environ.get("ARCHIVE_BUCKET")
_bucket = None


def bucket():
    global _bucket
    if _bucket is None:
        from google.cloud import storage
        _bucket = storage.Client().bucket(BUCKET)
    return _bucket


def list_datasets():
    if not BUCKET:
        return []
    out = [{"file": b.name.split("/", 1)[1], "bytes": b.size, "updated": b.updated}
           for b in bucket().client.list_blobs(BUCKET, prefix="daily/") if b.name.endswith(".csv")]
    return sorted(out, key=lambda x: x["file"], reverse=True)


ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
_fb_ready = False


def _verify(token):
    """Verify a Firebase ID token (signature, expiry, audience) with the Firebase Admin SDK."""
    global _fb_ready
    import firebase_admin
    from firebase_admin import auth
    if not _fb_ready:
        try:
            firebase_admin.get_app()
        except ValueError:
            import google.auth
            _, project = google.auth.default()
            firebase_admin.initialize_app(options={"projectId": os.environ.get("PROJECT_ID") or project})
        _fb_ready = True
    return auth.verify_id_token(token)


def admin_check(request):
    """Return (email, 200) for an allow-listed, verified Google account; otherwise (None, 401 or 403)."""
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None, 401
    try:
        claims = _verify(header[7:])
    except Exception:
        return None, 401
    email = (claims.get("email") or "").lower()
    if claims.get("email_verified") and email in ADMIN_EMAILS:
        return email, 200
    print(json.dumps({"severity": "WARNING", "message": "admin access denied", "email": email}))
    return None, 403


def admin_respond(payload, status=200):
    return (json.dumps(payload, default=iso), status, {
        "Content-Type": "application/json", "Cache-Control": "private, no-store", "Vary": "Authorization"})


def status():
    m = cached("map", 600, heatmap)
    alerts = sum(1 for _ in db.collection("alert_state").where("active", "==", True).stream())
    ev = db.collection("evaluations").document("_summary").get()
    return {"cities_total": len(NAMES), "cities_with_data": len(m),
            "newest_observation": max((p["ts"] for p in m if p.get("ts")), default=None),
            "active_alerts": alerts, "evaluation": ev.to_dict() if ev.exists else None}


def iso(o):
    return o.isoformat() if hasattr(o, "isoformat") else str(o)


def respond(payload, status=200, max_age=300):
    return (json.dumps(payload, default=iso), status, {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": f"public, max-age={max_age}",
    })


def hk(dt):
    return dt.strftime("%Y%m%dT%H")


def now_hour():
    return datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)


def cached(key, ttl, fn):
    hit = CACHE.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    val = fn()
    CACHE[key] = (time.time() + ttl, val)
    return val


def newest(collection, cid):
    base = now_hour()
    for k in range(4):
        snap = db.collection(collection).document(f"{cid}_{hk(base - timedelta(hours=k))}").get()
        if snap.exists:
            return snap.to_dict()
    return None


def history(cid, hours):
    base = now_hour()
    refs = [db.collection("observations").document(f"{cid}_{hk(base - timedelta(hours=k))}")
            for k in range(hours)]
    docs = [s.to_dict() for s in db.get_all(refs) if s.exists]
    return sorted(docs, key=lambda d: d["ts"])


def heatmap():
    base, out, pending = now_hour(), {}, dict(NAMES)
    for k in range(3):  # fall back to earlier hours for cities not yet written
        if not pending:
            break
        key = hk(base - timedelta(hours=k))
        refs = [db.collection("observations").document(f"{cid}_{key}") for cid in pending]
        for s in db.get_all(refs):
            if s.exists:
                d = s.to_dict()
                out[d["city_id"]] = {k2: d.get(k2) for k2 in
                                     ("city_id", "city", "lat", "lon", "us_aqi", "pm2_5", "ts")}
                pending.pop(d["city_id"], None)
    return list(out.values())


@functions_framework.http
def api(request):
    if request.method == "OPTIONS":
        return ("", 204, {"Access-Control-Allow-Origin": "*",
                          "Access-Control-Allow-Methods": "GET", "Access-Control-Allow-Headers": "*"})
    path = request.path.rstrip("/")
    if path.startswith("/api"):
        path = path[4:]
    cid = (request.args.get("city") or "").lower()

    if path in ("", "/cities"):
        return respond([{"city_id": city_id(n), "city": n, "lat": la, "lon": lo}
                        for n, la, lo in CITIES], max_age=3600)
    if path == "/map":
        return respond(cached("map", 600, heatmap), max_age=600)
    if path == "/alerts":
        docs = [d.to_dict() for d in db.collection("alert_state").where("active", "==", True).stream()]
        return respond(docs, max_age=120)

    if path == "/status":
        return respond(cached("status", 120, status), max_age=120)
    if path in ("/admin/datasets", "/admin/dataset"):
        who, code = admin_check(request)
        if not who:
            return admin_respond({"error": "sign in required" if code == 401 else "this account is not authorised"}, code)
        if path == "/admin/datasets":
            return admin_respond(list_datasets())
        name = request.args.get("file", "")
        if not BUCKET or not re.fullmatch(r"observations_\d{8}\.csv", name):
            return admin_respond({"error": "bad file"}, 400)
        blob = bucket().blob(f"daily/{name}")
        if not blob.exists():
            return admin_respond({"error": "not found"}, 404)
        return (blob.download_as_text(), 200, {
            "Content-Type": "text/csv", "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "private, no-store", "Vary": "Authorization"})

    if cid not in NAMES:
        return respond({"error": "unknown or missing ?city="}, 404, 0)

    if path == "/latest":
        d = cached(f"latest:{cid}", 300, lambda: newest("observations", cid))
        return respond(d, 200, 300) if d else respond({"error": "no data yet"}, 404, 0)
    if path == "/history":
        try:
            hours = max(1, min(int(request.args.get("hours", 72)), 168))
        except ValueError:
            hours = 72
        return respond(cached(f"hist:{cid}:{hours}", 300, lambda: history(cid, hours)))
    if path == "/forecast":
        d = cached(f"fc:{cid}", 300, lambda: newest("forecasts", cid))
        return respond(d, 200, 300) if d else respond({"error": "no forecast yet"}, 404, 0)
    if path == "/accuracy":
        snap = db.collection("evaluations").document(cid).get()
        return respond(snap.to_dict(), 200, 600) if snap.exists else respond(
            {"error": "no evaluation yet"}, 404, 0)
    return respond({"error": "not found"}, 404, 0)
