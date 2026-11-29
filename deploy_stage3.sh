#!/usr/bin/env bash
# Usage: PROJECT_ID=aerotrack-515414 ./deploy_stage3.sh
set -euo pipefail
: "${PROJECT_ID:?set PROJECT_ID}"
REGION=us-central1
BUCKET="${PROJECT_ID}-aerotrack-archive"
SCHED_SA="scheduler-sa@${PROJECT_ID}.iam.gserviceaccount.com"
EVAL_SA="evaluate-sa@${PROJECT_ID}.iam.gserviceaccount.com"
ARCH_SA="archive-sa@${PROJECT_ID}.iam.gserviceaccount.com"
SUB_SA="subscribe-sa@${PROJECT_ID}.iam.gserviceaccount.com"
API_SA="api-sa@${PROJECT_ID}.iam.gserviceaccount.com"
gcloud config set project "$PROJECT_ID"
cp functions/ingest/cities.py functions/evaluate/cities.py
cp functions/ingest/cities.py functions/subscribe/cities.py
cp functions/ingest/cities.py functions/api/cities.py

for n in evaluate archive subscribe; do
  gcloud iam service-accounts create "$n-sa" --display-name="AeroTrack $n" || true
done
add_role() { gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$1" --role="$2" --condition=None >/dev/null; }
add_role "$EVAL_SA" roles/datastore.user;   add_role "$EVAL_SA" roles/logging.logWriter
add_role "$ARCH_SA" roles/datastore.viewer; add_role "$ARCH_SA" roles/logging.logWriter
add_role "$SUB_SA"  roles/datastore.user;   add_role "$SUB_SA"  roles/logging.logWriter
add_role "$SUB_SA"  roles/firebasecloudmessaging.admin

# Cloud Storage bucket (free-tier region) with a lifecycle rule
gcloud storage buckets create "gs://$BUCKET" --location="$REGION" --uniform-bucket-level-access || true
cat > /tmp/lifecycle.json << 'JSON'
{"rule": [
  {"action": {"type": "SetStorageClass", "storageClass": "NEARLINE"}, "condition": {"age": 30}},
  {"action": {"type": "Delete"}, "condition": {"age": 365}}
]}
JSON
gcloud storage buckets update "gs://$BUCKET" --lifecycle-file=/tmp/lifecycle.json
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" --member="serviceAccount:$ARCH_SA" --role=roles/storage.objectAdmin >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" --member="serviceAccount:$API_SA" --role=roles/storage.objectViewer >/dev/null

deploy_private() { # name source entrypoint sa timeout [extra flags]
  gcloud functions deploy "aerotrack-$1" --gen2 --runtime=python312 --region="$REGION" \
    --source="./functions/$1" --entry-point="$2" --trigger-http --no-allow-unauthenticated \
    --service-account="$3" --memory=512Mi --timeout="$4" --max-instances=1 "${@:5}"
  gcloud run services add-iam-policy-binding "aerotrack-$1" --region="$REGION" \
    --member="serviceAccount:$SCHED_SA" --role=roles/run.invoker >/dev/null
}
deploy_private evaluate evaluate "$EVAL_SA" 540s --set-env-vars="EVAL_HOURS=72"
deploy_private archive archive "$ARCH_SA" 300s --set-env-vars="ARCHIVE_BUCKET=${BUCKET}"

gcloud functions deploy aerotrack-subscribe --gen2 --runtime=python312 --region="$REGION" \
  --source=./functions/subscribe --entry-point=subscribe --trigger-http --allow-unauthenticated \
  --service-account="$SUB_SA" --memory=256Mi --timeout=30s --max-instances=2

gcloud functions deploy aerotrack-api --gen2 --runtime=python312 --region="$REGION" \
  --source=./functions/api --entry-point=api --trigger-http --allow-unauthenticated \
  --service-account="$API_SA" --memory=512Mi --timeout=30s --max-instances=5 \
  --set-env-vars="^#^ARCHIVE_BUCKET=${BUCKET}#PROJECT_ID=${PROJECT_ID}#ADMIN_EMAILS=${ADMIN_EMAILS:-}"

make_job() { # name schedule service
  local url; url=$(gcloud functions describe "aerotrack-$3" --gen2 --region="$REGION" --format='value(serviceConfig.uri)')
  local args=(--location="$REGION" --schedule="$2" --time-zone="Asia/Kolkata" --uri="$url" --http-method=POST
    --oidc-service-account-email="$SCHED_SA" --oidc-token-audience="$url" --attempt-deadline=540s
    --max-retry-attempts=2 --min-backoff=60s)
  gcloud scheduler jobs create http "$1" "${args[@]}" 2>/dev/null || gcloud scheduler jobs update http "$1" "${args[@]}"
}
make_job aerotrack-evaluate-daily "30 5 * * *" evaluate
make_job aerotrack-archive-daily  "0 6 * * *"  archive

echo "Fire both once to test:"
echo "  gcloud scheduler jobs run aerotrack-archive-daily --location=$REGION"
echo "  gcloud scheduler jobs run aerotrack-evaluate-daily --location=$REGION"
