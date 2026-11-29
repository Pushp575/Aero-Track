#!/usr/bin/env bash
# AeroTrack: build the whole project in an empty GCP project, or repair an existing one. Safe to rerun.
#
# Cannot be scripted (do these once, by hand):
#   - a billing account linked to the project, and a budget alert (Billing > Budgets)
#   - Firebase added to the project and upgraded to the Blaze plan; `firebase login`
#   - Firebase Authentication enabled with the Google sign-in provider (Admin panel)
#   - a Firebase web app registered, and web/firebase-config.js filled in (API key, app ID, VAPID key)
#   - (optional) a Monitoring uptime check on https://<project>.web.app/api/latest?city=delhi
#
# Usage:
#   PROJECT_ID=aerotrack-515414 ALERT_EMAIL=you@gmail.com OPENAQ_API_KEY=... bash deploy_all.sh
# Optional variables:
#   ADMIN_EMAILS   comma-separated Google accounts allowed into the Admin panel (default: ALERT_EMAIL)
#   SMTP_USER, SMTP_APP_PASSWORD, ALERT_EMAILS   enable e-mail alerts (password goes to Secret Manager)
#   SKIP_DISCOVERY=1   keep the saved OpenAQ stations   RUN_BACKFILL=1   load 3 days of history
#   EVAL_HOURS (default 48)   MAX_AGE_H (default 24)
set -euo pipefail
: "${PROJECT_ID:?set PROJECT_ID}"
: "${ALERT_EMAIL:?set ALERT_EMAIL (Cloud Monitoring notifications)}"
REGION=us-central1
cd "$(dirname "$0")"
export PROJECT_ID
export ADMIN_EMAILS="${ADMIN_EMAILS:-$ALERT_EMAIL}"   # accounts allowed into the Admin panel

run_stage() {  # run a stage; retry once because IAM changes can take a minute to propagate
  local name="$1"; shift
  echo; echo "=== $name ==="
  for attempt in 1 2; do
    if "$@"; then return 0; fi
    echo "  '$name' failed (attempt $attempt); waiting 45 s and retrying"; sleep 45
  done
  echo "  '$name' failed twice, stopping."; exit 1
}

ensure_openaq_secret() {
  if ! gcloud secrets describe openaq-api-key >/dev/null 2>&1; then
    : "${OPENAQ_API_KEY:?set OPENAQ_API_KEY the first time (the secret does not exist yet)}"
    gcloud secrets create openaq-api-key --replication-policy=automatic
    printf '%s' "$OPENAQ_API_KEY" | gcloud secrets versions add openaq-api-key --data-file=-
  fi
}

discover_stations() {
  pip install --user -q google-cloud-firestore requests
  OPENAQ_API_KEY="$(gcloud secrets versions access latest --secret=openaq-api-key)" python3 scripts/openaq_discover.py
}

setup_monitoring() {
  local channel
  channel=$(gcloud beta monitoring channels list --filter='displayName="AeroTrack email"' --format='value(name)' | head -n1)
  if [[ -z "$channel" ]]; then
    channel=$(gcloud beta monitoring channels create --display-name="AeroTrack email" --type=email \
      --channel-labels=email_address="$ALERT_EMAIL" --format='value(name)')
  fi
  gcloud logging metrics describe aerotrack_ingest_errors >/dev/null 2>&1 || \
    gcloud logging metrics create aerotrack_ingest_errors --description="ERROR logs from the ingest function" \
      --log-filter='resource.type="cloud_run_revision" AND resource.labels.service_name="aerotrack-ingest" AND severity>=ERROR'
  if [[ -z "$(gcloud alpha monitoring policies list --filter='displayName="AeroTrack ingest errors"' --format='value(name)')" ]]; then
    cat > /tmp/aerotrack-policy.json << 'JSON'
{
  "displayName": "AeroTrack ingest errors",
  "combiner": "OR",
  "conditions": [{
    "displayName": "Ingest error logged",
    "conditionThreshold": {
      "filter": "metric.type=\"logging.googleapis.com/user/aerotrack_ingest_errors\" AND resource.type=\"cloud_run_revision\"",
      "comparison": "COMPARISON_GT", "thresholdValue": 0, "duration": "0s",
      "aggregations": [{"alignmentPeriod": "300s", "perSeriesAligner": "ALIGN_SUM"}]
    }
  }],
  "notificationChannels": ["CHANNEL_NAME"],
  "alertStrategy": {"autoClose": "1800s"}
}
JSON
    sed -i "s|CHANNEL_NAME|$channel|" /tmp/aerotrack-policy.json
    gcloud alpha monitoring policies create --policy-from-file=/tmp/aerotrack-policy.json
  fi
  if [[ -z "$(gcloud monitoring dashboards list --filter='displayName="AeroTrack"' --format='value(name)')" ]]; then
    gcloud monitoring dashboards create --config-from-file=infra/monitoring-dashboard.json
  fi
}

tune_settings() {  # values that were tuned by hand during testing, now recorded in code
  gcloud run services update aerotrack-evaluate --region="$REGION" --update-env-vars="EVAL_HOURS=${EVAL_HOURS:-48}" --quiet
  gcloud run services update aerotrack-groundtruth --region="$REGION" --update-env-vars="MAX_AGE_H=${MAX_AGE_H:-24}" --quiet
}

gcloud config set project "$PROJECT_ID"
run_stage "1/7 core: APIs, Firestore, service accounts, ingest, hourly job" bash deploy.sh
run_stage "2/7 alert function, query API, Secret Manager" bash deploy_stage2.sh
run_stage "3/7 evaluate, archive, subscribe, Cloud Storage bucket, daily jobs" bash deploy_stage3.sh

echo; echo "=== 4/7 OpenAQ key and station discovery ==="
ensure_openaq_secret
if [[ -z "${SKIP_DISCOVERY:-}" ]]; then discover_stations; else echo "  skipped (SKIP_DISCOVERY set)"; fi
if [[ -n "${RUN_BACKFILL:-}" ]]; then python3 scripts/backfill.py --days 3; fi

run_stage "5/7 ground-truth function and updated ingest/evaluate" bash deploy_stage4.sh
run_stage "6/7 Cloud Monitoring: notification channel, log metric, alert policy, dashboard" setup_monitoring
run_stage "7/7 dashboard on Firebase Hosting" firebase deploy --only hosting --project "$PROJECT_ID"
tune_settings

echo; echo "=== Done ==="
gcloud run services list --region="$REGION" --format="table(metadata.name,status.url)"
gcloud scheduler jobs list --location="$REGION" --format="table(name.basename(),schedule,state)"
echo "Dashboard: https://${PROJECT_ID}.web.app"
