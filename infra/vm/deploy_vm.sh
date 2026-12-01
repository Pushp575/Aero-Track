#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-aerotrack-515414}"
ZONE="${ZONE:-us-central1-a}"
VM_NAME="${VM_NAME:-aerotrack-vm}"
SA_NAME="aerotrack-vm-sa"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud config set project "$PROJECT_ID"
gcloud services enable compute.googleapis.com

gcloud iam service-accounts describe "$SA_EMAIL" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$SA_NAME" \
    --display-name="AeroTrack Compute Engine VM Service Account"

for role in roles/datastore.user roles/storage.objectViewer roles/logging.logWriter roles/monitoring.metricWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="$role" >/dev/null
done

gcloud compute firewall-rules describe allow-http-aerotrack >/dev/null 2>&1 || \
  gcloud compute firewall-rules create allow-http-aerotrack \
    --allow=tcp:80 \
    --target-tags=http-server \
    --description="Allow HTTP traffic to AeroTrack VM"

gcloud compute instances describe "$VM_NAME" --zone="$ZONE" >/dev/null 2>&1 || \
  gcloud compute instances create "$VM_NAME" \
    --zone="$ZONE" \
    --machine-type=e2-micro \
    --image-family=ubuntu-2404-lts-amd64 \
    --image-project=ubuntu-os-cloud \
    --boot-disk-size=30GB \
    --boot-disk-type=pd-standard \
    --service-account="$SA_EMAIL" \
    --scopes=https://www.googleapis.com/auth/cloud-platform \
    --tags=http-server

echo "VM ready. SSH with: gcloud compute ssh $VM_NAME --zone=$ZONE"
