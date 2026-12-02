#!/usr/bin/env bash
# Run in Google Cloud Shell AFTER deploying a revision that includes the worker.
set -euo pipefail

project=${1:?Usage: enable-telegram-queue.sh PROJECT [REGION] [SERVICE] [QUEUE] [CANDIDATE_TAG]}
region=${2:-us-central1}
service=${3:-tg-notion-clipper}
queue=${4:-clipper-telegram}
candidate_tag=${5:-}
cloud=(--project "$project" --quiet)
url=$(gcloud run services describe "$service" --region "$region" "${cloud[@]}" --format='value(status.url)')
if ! gcloud run services describe "$service" --region "$region" "${cloud[@]}" --format=json | python3 -c '
import json, sys
containers = json.load(sys.stdin)["spec"]["template"]["spec"]["containers"]
sys.exit(not any(
    item["name"] == "TELEGRAM_STATE_BUCKET" and (item.get("value") or item.get("valueFrom"))
    for container in containers for item in container.get("env", [])
))
'; then
    echo 'Configure TELEGRAM_STATE_BUCKET before enabling the bounded Telegram queue.' >&2
    exit 1
fi
identity=$(gcloud run services describe "$service" --region "$region" "${cloud[@]}" --format='value(spec.template.spec.serviceAccountName)')
if [[ -z $identity ]]; then
    number=$(gcloud projects describe "$project" --format='value(projectNumber)')
    identity="$number-compute@developer.gserviceaccount.com"
fi
gcloud services enable cloudtasks.googleapis.com "${cloud[@]}"
if gcloud tasks queues describe "$queue" --location "$region" "${cloud[@]}" >/dev/null 2>&1; then
    operation=update
else
    operation=create
fi
gcloud tasks queues "$operation" "$queue" --location "$region" "${cloud[@]}" \
    --max-concurrent-dispatches=2 --max-dispatches-per-second=2 \
    --max-attempts=4 --max-retry-duration=0s --min-backoff=30s --max-backoff=120s --max-doublings=2
gcloud tasks queues add-iam-policy-binding "$queue" --location "$region" "${cloud[@]}" \
    --member="serviceAccount:$identity" --role=roles/cloudtasks.enqueuer
rollout=()
if [[ -n $candidate_tag ]]; then
    rollout=(--no-traffic --tag "$candidate_tag")
fi
gcloud run services update "$service" --region "$region" "${cloud[@]}" \
    "${rollout[@]}" \
    --update-env-vars="TELEGRAM_DELIVERY_MODE=cloud_tasks,TASKS_PROJECT=$project,TASKS_LOCATION=$region,TASKS_QUEUE=$queue,TASKS_WORKER_URL=$url"
