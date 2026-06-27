#!/usr/bin/env bash
# Deploy transit-router to Google Cloud. Idempotent-ish reference script — read it,
# don't run it blind. Requires: gcloud, a billing-enabled project, owner/editor.
set -euo pipefail

# ---- configuration (edit these) ---------------------------------------------
PROJECT="${GCP_PROJECT:?set GCP_PROJECT}"
REGION="${REGION:-us-central1}"
REPO="transit"                                   # Artifact Registry repo
GTFS_RT_URL="${GTFS_RT_URL:?set GTFS_RT_URL}"
GTFS_STATIC_FEED="/app/data/feed.zip"            # bundle into the image, or mount
TOPIC="gtfs-delays"
SUB_REDIS="gtfs-delays-to-redis"
REDIS_INSTANCE="gtfs-delays"
CONNECTOR="transit-conn"                          # Serverless VPC Access connector
DATASET="transit"
AR="${REGION}-docker.pkg.dev/${PROJECT}/${REPO}"

# ---- 1. enable APIs ---------------------------------------------------------
gcloud services enable \
  run.googleapis.com cloudscheduler.googleapis.com pubsub.googleapis.com \
  redis.googleapis.com bigquery.googleapis.com artifactregistry.googleapis.com \
  vpcaccess.googleapis.com secretmanager.googleapis.com --project "$PROJECT"

# ---- 2. artifact registry + images ------------------------------------------
gcloud artifacts repositories create "$REPO" --repository-format=docker \
  --location="$REGION" --project "$PROJECT" || true
gcloud builds submit --tag "${AR}/api:latest"    -f Dockerfile.api    --project "$PROJECT"
gcloud builds submit --tag "${AR}/worker:latest" -f Dockerfile.worker --project "$PROJECT"

# ---- 3. Pub/Sub: topic + one subscription per consumer (fan-out) ------------
gcloud pubsub topics create "$TOPIC" --project "$PROJECT" || true
gcloud pubsub subscriptions create "$SUB_REDIS" --topic "$TOPIC" \
  --ack-deadline=30 --project "$PROJECT" || true
# (add e.g. gtfs-delays-to-bq as a second subscription to split the sinks)

# ---- 4. Memorystore (Redis) + VPC connector (serverless -> private IP) -------
gcloud redis instances create "$REDIS_INSTANCE" --size=1 --region="$REGION" \
  --redis-version=redis_7_0 --project "$PROJECT" || true
REDIS_HOST=$(gcloud redis instances describe "$REDIS_INSTANCE" \
  --region="$REGION" --project "$PROJECT" --format='value(host)')
gcloud compute networks vpc-access connectors create "$CONNECTOR" \
  --region="$REGION" --range=10.8.0.0/28 --project "$PROJECT" || true

# ---- 5. BigQuery dataset + tables -------------------------------------------
bq --project_id="$PROJECT" mk -d "$DATASET" || true
bq --project_id="$PROJECT" query --use_legacy_sql=false < infra/bigquery/schema.sql

# ---- 6. secret for the realtime URL (if it carries a key) -------------------
printf '%s' "$GTFS_RT_URL" | gcloud secrets create gtfs-rt-url --data-file=- \
  --project "$PROJECT" || \
printf '%s' "$GTFS_RT_URL" | gcloud secrets versions add gtfs-rt-url --data-file=- \
  --project "$PROJECT"

COMMON_ENV="GCP_PROJECT=${PROJECT},GTFS_STATIC_FEED=${GTFS_STATIC_FEED},\
PUBSUB_TOPIC=${TOPIC},PUBSUB_SUBSCRIPTION=${SUB_REDIS},\
REDIS_HOST=${REDIS_HOST},REDIS_PORT=6379,BQ_DATASET=${DATASET}"

# ---- 7. Routing API (Cloud Run service) -------------------------------------
gcloud run deploy transit-router-api --image "${AR}/api:latest" \
  --region "$REGION" --project "$PROJECT" --allow-unauthenticated \
  --vpc-connector "$CONNECTOR" \
  --set-env-vars "$COMMON_ENV" \
  --set-secrets "GTFS_RT_URL=gtfs-rt-url:latest"

# ---- 8. Subscriber (Cloud Run service, always-on, Redis + BigQuery sink) -----
gcloud run deploy transit-router-subscriber --image "${AR}/worker:latest" \
  --region "$REGION" --project "$PROJECT" --no-allow-unauthenticated \
  --vpc-connector "$CONNECTOR" --min-instances 1 \
  --command python --args=-m,transit_router.gcp.subscriber \
  --set-env-vars "$COMMON_ENV"

# ---- 9. Poller (Cloud Run job) + Cloud Scheduler every 30s ------------------
gcloud run jobs create transit-router-poller --image "${AR}/worker:latest" \
  --region "$REGION" --project "$PROJECT" \
  --set-env-vars "$COMMON_ENV" --set-secrets "GTFS_RT_URL=gtfs-rt-url:latest" || true
# Cloud Scheduler cron has 1-minute granularity, so schedule two staggered runs
# 30s apart to hit a 30-second cadence.
gcloud scheduler jobs create http transit-router-poll-00 \
  --location "$REGION" --project "$PROJECT" --schedule "* * * * *" \
  --uri "https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT}/jobs/transit-router-poller:run" \
  --http-method POST --oauth-service-account-email \
  "$(gcloud config get-value account)" || true
gcloud scheduler jobs create http transit-router-poll-30 \
  --location "$REGION" --project "$PROJECT" --schedule "* * * * *" \
  --time-zone "UTC" --uri "https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT}/jobs/transit-router-poller:run" \
  --http-method POST --headers "X-Delay=30" \
  --oauth-service-account-email "$(gcloud config get-value account)" || true
# NOTE: the :30 run needs a 30s offset. Simplest robust options instead of the
# header hack above: run the poller as a tiny always-on loop (sleep 30), or use
# Cloud Tasks with a schedule time. See infra/README.md.

echo "Done. API URL:"
gcloud run services describe transit-router-api --region "$REGION" \
  --project "$PROJECT" --format='value(status.url)'
