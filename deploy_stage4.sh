#!/usr/bin/env bash
# Usage: PROJECT_ID=aerotrack-515414 ./deploy_stage4.sh
# Prerequisites: secret openaq-api-key exists, and scripts/openaq_discover.py has been run.
set -euo pipefail
: "${PROJECT_ID:?set PROJECT_ID}"
REGION=us-central1
GT_SA="groundtruth-sa@${PROJECT_ID}.iam.gserviceaccount.com"
INGEST_SA="ingest-sa@${PROJECT_ID}.iam.gserviceaccount.com"
gcloud config set project "$PROJECT_ID"
gcloud secrets describe openaq-api-key >/dev/null

gcloud iam service-accounts create groundtruth-sa --display-name="AeroTrack ground truth" || true
sleep 15
add_role() { gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$1" --role="$2" --condition=None >/dev/null; }
add_role "$GT_SA" roles/datastore.user
add_role "$GT_SA" roles/logging.logWriter
gcloud secrets add-iam-policy-binding openaq-api-key \
  --member="serviceAccount:$GT_SA" --role=roles/secretmanager.secretAccessor >/dev/null

gcloud functions deploy aerotrack-groundtruth --gen2 --runtime=python312 --region="$REGION" \
  --source=./functions/groundtruth --entry-point=groundtruth --trigger-http --no-allow-unauthenticated \
  --service-account="$GT_SA" --memory=256Mi --timeout=280s --max-instances=1 \
  --set-secrets=OPENAQ_API_KEY=openaq-api-key:latest
gcloud run services add-iam-policy-binding aerotrack-groundtruth --region="$REGION" \
  --member="serviceAccount:$INGEST_SA" --role=roles/run.invoker >/dev/null
GT_URL=$(gcloud functions describe aerotrack-groundtruth --gen2 --region="$REGION" --format='value(serviceConfig.uri)')

# Ingest now calls ground truth after its own work, so give it more time (keeps ALERT_URL via --update-env-vars)
cp functions/ingest/cities.py functions/evaluate/cities.py
gcloud functions deploy aerotrack-ingest --gen2 --runtime=python312 --region="$REGION" \
  --source=./functions/ingest --entry-point=ingest --trigger-http --no-allow-unauthenticated \
  --service-account="$INGEST_SA" --memory=256Mi --timeout=300s --max-instances=1 \
  --update-env-vars="GROUNDTRUTH_URL=${GT_URL}"
gcloud scheduler jobs update http aerotrack-ingest-hourly --location="$REGION" --attempt-deadline=320s

# Evaluate with station verification
gcloud functions deploy aerotrack-evaluate --gen2 --runtime=python312 --region="$REGION" \
  --source=./functions/evaluate --entry-point=evaluate --trigger-http --no-allow-unauthenticated \
  --service-account="evaluate-sa@${PROJECT_ID}.iam.gserviceaccount.com" --memory=512Mi --timeout=540s \
  --max-instances=1 --update-env-vars="EVAL_HOURS=72"

echo "Done. Fire ingest once and check ground_truth:"
echo "  gcloud scheduler jobs run aerotrack-ingest-hourly --location=$REGION"
