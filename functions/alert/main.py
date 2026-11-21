"""AeroTrack alert function: threshold rules with hysteresis.

Called by the ingest function after every hourly run (private, IAM-authenticated).
State per city lives in alert_state/{city_id}. Notifications go out only when the
state CHANGES (OK -> ALERT at AQI >= TRIGGER, ALERT -> OK only below CLEAR).
Channels: Firebase Cloud Messaging (topics) and e-mail (Gmail SMTP, password in Secret Manager).
"""
import json
import os
import smtplib
from email.message import EmailMessage

import functions_framework
from google.cloud import firestore

TRIGGER = int(os.environ.get("AQI_TRIGGER", 200))
CLEAR = int(os.environ.get("AQI_CLEAR", 180))
db = firestore.Client()
_messaging = None


def log(severity, message, **fields):
    print(json.dumps({"severity": severity, "message": message, **fields}))


def messaging():
    global _messaging
    if _messaging is None:
        import firebase_admin
        from firebase_admin import messaging as m
        try:
            firebase_admin.get_app()
        except ValueError:
            firebase_admin.initialize_app()
        _messaging = m
    return _messaging


def send_push(change):
    m = messaging()
    title = ("AQI ALERT: " if change["state"] == "ALERT" else "AQI back to normal: ") + change["city"]
    body = f"US AQI is {change['aqi']} (alert at {TRIGGER}, clears below {CLEAR})."
    for topic in (f"aqi-{change['city_id']}", "aqi-all"):
        m.send(m.Message(notification=m.Notification(title=title, body=body), topic=topic))


def send_email(changes):
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASSWORD")
    to = [a.strip() for a in os.environ.get("ALERT_EMAILS", "").split(",") if a.strip()]
    if not (user and password and to):
        return False
    msg = EmailMessage()
    msg["Subject"] = f"AeroTrack: {len(changes)} air-quality alert change(s)"
    msg["From"], msg["To"] = user, ", ".join(to)
    msg.set_content("\n".join(
        f"{c['city']}: {c['state']} (US AQI {c['aqi']})" for c in changes))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, password)
        s.send_message(msg)
    return True


@functions_framework.http
def alert(request):
    data = request.get_json(silent=True) or {}
    readings = [r for r in data.get("readings", []) if r.get("us_aqi") is not None]
    refs = [db.collection("alert_state").document(r["city_id"]) for r in readings]
    states = {s.id: (s.to_dict() or {}) for s in db.get_all(refs)}

    changes, batch = [], db.batch()
    for r in readings:
        aqi, cid = r["us_aqi"], r["city_id"]
        active = states.get(cid, {}).get("active", False)
        new_state = None
        if not active and aqi >= TRIGGER:
            new_state = "ALERT"
        elif active and aqi < CLEAR:
            new_state = "OK"
        if new_state:
            changes.append({"city_id": cid, "city": r["city"], "aqi": aqi, "state": new_state})
            batch.set(db.collection("alert_state").document(cid), {
                "city_id": cid, "city": r["city"], "active": new_state == "ALERT",
                "aqi": aqi, "changed_at": firestore.SERVER_TIMESTAMP,
            })
    if changes:
        batch.commit()

    sent = {"push": 0, "email": False}
    for c in changes:
        try:
            send_push(c)
            sent["push"] += 1
        except Exception as e:
            log("WARNING", "push failed", city=c["city_id"], error=str(e))
    if changes:
        try:
            sent["email"] = send_email(changes)
        except Exception as e:
            log("WARNING", "email failed", error=str(e))

    log("INFO", "alert evaluation finished", checked=len(readings), changes=len(changes), sent=sent)
    return (json.dumps({"checked": len(readings), "changes": changes, "sent": sent}),
            200, {"Content-Type": "application/json"})
