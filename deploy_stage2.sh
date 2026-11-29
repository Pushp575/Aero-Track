#!/usr/bin/env bash
# Usage:
#   PROJECT_ID=aerotrack-515414 \
#   SMTP_USER=you@gmail.com SMTP_APP_PASSWORD='xxxx xxxx xxxx xxxx' ALERT_EMAILS=you@gmail.com \
#   ./deploy_stage2.sh
# SMTP_* are optional: without them e-mail is skipped and push/dashboard alerts still work.
set -euo pipefail
: "${PROJECT_ID:?set PROJECT_ID}"
REGION=us-central1
INGEST_SA="ingest-sa@${PROJECT_ID}.iam.gserviceaccount.com"
ALERT_SA="alert-sa@${PROJECT_ID}.iam.gserviceaccount.com"
API_SA="api-sa@${PROJECT_ID}.iam.gserviceaccount.com"
gcloud config set project "$PROJECT_ID"
cp functions/ingest/cities.py functions/api/cities.py

gcloud services enable secretmanager.googleapis.com fcm.googleapis.com firebase.googleapis.com

# Service accounts (least privilege)
gcloud iam service-accounts create alert-sa --display-name="AeroTrack alert" || true
gcloud iam service-accounts create api-sa --display-name="AeroTrack read-only API" || true
add_role() { gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$1" --role="$2" --condition=None >/dev/null; }
add_role "$ALERT_SA" roles/datastore.user
add_role "$ALERT_SA" roles/logging.logWriter
add_role "$ALERT_SA" roles/firebasecloudmessaging.admin
add_role "$API_SA" roles/datastore.viewer          # read-only
add_role "$API_SA" roles/logging.logWriter

# Secret Manager: SMTP app password (optional)
SECRET_FLAG=""
if [[ -n "${SMTP_APP_PASSWORD:-}" ]]; then
  gcloud secrets describe smtp-password >/dev/null 2>&1 || \
    gcloud secrets create smtp-password --replication-policy=automatic
  printf '%s' "$SMTP_APP_PASSWORD" | gcloud secrets versions add smtp-password --data-file=-
  gcloud secrets add-iam-policy-binding smtp-password \
    --member="serviceAccount:$ALERT_SA" --role=roles/secretmanager.secretAccessor >/dev/null
  SECRET_FLAG="--set-secrets=SMTP_PASSWORD=smtp-password:latest"
fi

# Alert function (private)
gcloud functions deploy aerotrack-alert --gen2 --runtime=python312 --region="$REGION" \
  --source=./functions/alert --entry-point=alert --trigger-http --no-allow-unauthenticated \
  --service-account="$ALERT_SA" --memory=256Mi --timeout=120s --max-instances=2 \
  --set-env-vars="^#^SMTP_USER=${SMTP_USER:-}#ALERT_EMAILS=${ALERT_EMAILS:-}" $SECRET_FLAG
ALERT_URL=$(gcloud functions describe aerotrack-alert --gen2 --region="$REGION" --format='value(serviceConfig.uri)')
gcloud run services add-iam-policy-binding aerotrack-alert --region="$REGION" \
  --member="serviceAccount:$INGEST_SA" --role=roles/run.invoker >/dev/null

# Redeploy ingest so it knows where the alert function lives
gcloud functions deploy aerotrack-ingest --gen2 --runtime=python312 --region="$REGION" \
  --source=./functions/ingest --entry-point=ingest --trigger-http --no-allow-unauthenticated \
  --service-account="$INGEST_SA" --memory=256Mi --timeout=300s --max-instances=1 \
  --update-env-vars="ALERT_URL=${ALERT_URL}"

# Query API (public, read-only service account)
gcloud functions deploy aerotrack-api --gen2 --runtime=python312 --region="$REGION" \
  --source=./functions/api --entry-point=api --trigger-http --allow-unauthenticated \
  --service-account="$API_SA" --memory=512Mi --timeout=30s --max-instances=5
API_URL=$(gcloud functions describe aerotrack-api --gen2 --region="$REGION" --format='value(serviceConfig.uri)')

echo "ALERT_URL=$ALERT_URL"
echo "API_URL=$API_URL"
echo "Test:  curl \"$API_URL/latest?city=delhi\""
