#!/usr/bin/env bash
# Usage: PROJECT_ID=your-project-id ./deploy.sh
set -euo pipefail
: "${PROJECT_ID:?set PROJECT_ID}"
REGION=us-central1
INGEST_SA="ingest-sa@${PROJECT_ID}.iam.gserviceaccount.com"
SCHED_SA="scheduler-sa@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud config set project "$PROJECT_ID"

# 1. APIs
gcloud services enable run.googleapis.com cloudfunctions.googleapis.com \
  cloudbuild.googleapis.com cloudscheduler.googleapis.com firestore.googleapis.com \
  artifactregistry.googleapis.com storage.googleapis.com eventarc.googleapis.com \
  logging.googleapis.com monitoring.googleapis.com

# 2. Firestore (Native mode). Location is permanent -- skip if already created.
gcloud firestore databases create --location="$REGION" --type=firestore-native || true

# 3. Service accounts, least privilege
gcloud iam service-accounts create ingest-sa --display-name="AeroTrack ingest" || true
gcloud iam service-accounts create scheduler-sa --display-name="AeroTrack scheduler" || true
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$INGEST_SA" --role=roles/datastore.user
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$INGEST_SA" --role=roles/logging.logWriter

# 4. Deploy ingest function (private: no public access)
gcloud functions deploy aerotrack-ingest --gen2 --runtime=python312 \
  --region="$REGION" --source=./functions/ingest --entry-point=ingest \
  --trigger-http --no-allow-unauthenticated \
  --service-account="$INGEST_SA" \
  --memory=256Mi --timeout=300s --max-instances=1

# 5. Only scheduler-sa may invoke it
gcloud run services add-iam-policy-binding aerotrack-ingest --region="$REGION" \
  --member="serviceAccount:$SCHED_SA" --role=roles/run.invoker

# 6. Hourly Scheduler job (minute 5, IST) with OIDC auth and retries
URL=$(gcloud functions describe aerotrack-ingest --gen2 --region="$REGION" \
  --format='value(serviceConfig.uri)')
JOB_ARGS=(--location="$REGION" --schedule="5 * * * *" --time-zone="Asia/Kolkata"
  --uri="$URL" --http-method=POST
  --oidc-service-account-email="$SCHED_SA" --oidc-token-audience="$URL"
  --attempt-deadline=320s --max-retry-attempts=3 --min-backoff=30s)
gcloud scheduler jobs create http aerotrack-ingest-hourly "${JOB_ARGS[@]}" 2>/dev/null \
  || gcloud scheduler jobs update http aerotrack-ingest-hourly "${JOB_ARGS[@]}"

# 7. Fire once now
gcloud scheduler jobs run aerotrack-ingest-hourly --location="$REGION"
echo "Done. Check logs:  gcloud functions logs read aerotrack-ingest --gen2 --region=$REGION --limit=20"
