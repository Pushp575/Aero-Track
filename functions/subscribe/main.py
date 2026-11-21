"""AeroTrack subscribe function: subscribes a browser's FCM token to an alert topic.
Public endpoint (called by the dashboard through Firebase Hosting at /subscribe)."""
import hashlib
import json

import functions_framework
import firebase_admin
from firebase_admin import messaging
from google.cloud import firestore

from cities import CITIES, city_id

db = firestore.Client()
VALID = {city_id(c[0]) for c in CITIES}
try:
    firebase_admin.get_app()
except ValueError:
    firebase_admin.initialize_app()
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type"}


def reply(obj, status=200):
    return json.dumps(obj), status, {"Content-Type": "application/json", **CORS}


@functions_framework.http
def subscribe(request):
    if request.method == "OPTIONS":
        return "", 204, {**CORS, "Access-Control-Allow-Methods": "POST"}
    data = request.get_json(silent=True) or {}
    token, scope = data.get("token"), data.get("city_id", "all")
    if not isinstance(token, str) or not 20 < len(token) < 4096:
        return reply({"error": "bad token"}, 400)
    if scope != "all" and scope not in VALID:
        return reply({"error": "unknown city"}, 400)
    topic = "aqi-all" if scope == "all" else f"aqi-{scope}"
    res = messaging.subscribe_to_topic([token], topic)
    if res.failure_count:
        return reply({"error": "subscription failed"}, 400)
    db.collection("subscribers").document(hashlib.sha1((token + topic).encode()).hexdigest()).set({
        "city_id": scope, "topic": topic, "token": token, "created_at": firestore.SERVER_TIMESTAMP})
    return reply({"subscribed": topic})
