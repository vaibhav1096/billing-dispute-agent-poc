#!/usr/bin/env bash
# Safe Teardown Script for billing-dispute-agent-poc (M3 Zero-Idle Guardrail)
#
# Deletes runtime artifacts and temporary explicit caches cleanly.
# Requires `--confirm` to prevent accidental execution.
#
# Usage:
#   ./scripts/teardown.sh --confirm [--include-model-armor] [--include-bq]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ -z "${GOOGLE_CLOUD_PROJECT:-}" && -f "${REPO_ROOT}/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/.env"
  set +a
fi

CONFIRM=false
INCLUDE_MODEL_ARMOR=false
INCLUDE_BQ=false

for arg in "$@"; do
  case "${arg}" in
    --confirm) CONFIRM=true ;;
    --include-model-armor) INCLUDE_MODEL_ARMOR=true ;;
    --include-bq) INCLUDE_BQ=true ;;
    *)
      echo "Unknown flag: ${arg}"
      echo "Usage: $0 --confirm [--include-model-armor] [--include-bq]"
      exit 2
      ;;
  esac
done

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:?Set GOOGLE_CLOUD_PROJECT or define it in .env}"
REGION="${GCP_REGION:-us-central1}"
SERVICE_NAME="${CLOUD_RUN_SERVICE_NAME:-billing-dispute-agent}"
AR_REPO="${ARTIFACT_REGISTRY_REPO:-billing-agent-repo}"
MA_LOCATION="${MODEL_ARMOR_LOCATION:-us-central1}"
MA_TEMPLATE="${MODEL_ARMOR_TEMPLATE_ID:-billing-dispute-guardrail}"
BQ_DATASET_NAME="${BQ_DATASET:-billing_agent_poc}"

if [[ "${CONFIRM}" != "true" ]]; then
  echo "DRY-RUN ONLY (pass --confirm to execute teardown):"
  echo "  1. Delete any active Vertex AI explicit context caches (global)"
  echo "  2. Delete Cloud Run service '${SERVICE_NAME}' in ${REGION}"
  echo "  3. Delete Artifact Registry repo '${AR_REPO}' in ${REGION}"
  if [[ "${INCLUDE_MODEL_ARMOR}" == "true" ]]; then
    echo "  4. Delete Model Armor template '${MA_TEMPLATE}' in ${MA_LOCATION}"
  fi
  if [[ "${INCLUDE_BQ}" == "true" ]]; then
    echo "  5. Delete BigQuery dataset '${PROJECT_ID}:${BQ_DATASET_NAME}'"
  fi
  exit 0
fi

echo "=== Tearing down runtime resources in project=${PROJECT_ID} ==="

# 1. Clean any active Vertex AI explicit context caches
env -u CLOUDSDK_CONFIG uv run python -c "
import os
from google import genai
c = genai.Client(vertexai=True, project=os.environ['GOOGLE_CLOUD_PROJECT'], location='global')
deleted = 0
for cache in list(c.caches.list()):
    c.caches.delete(name=cache.name)
    deleted += 1
print(f'Deleted {deleted} explicit context cache(s).')
" || true

# 2. Destroy Terraform-managed runtime stack (Cloud Run, runtime SA/IAM, Artifact Registry)
TF_DIR="${REPO_ROOT}/deployment/terraform"
if [[ -f "${TF_DIR}/terraform.tfstate" ]] && command -v terraform >/dev/null 2>&1; then
  echo "--- Destroying Terraform-managed runtime infrastructure ---"
  env -u CLOUDSDK_CONFIG terraform -chdir="${TF_DIR}" destroy -auto-approve \
    -var="project_id=${PROJECT_ID}" \
    -var="region=${REGION}" \
    -var="container_image=${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${SERVICE_NAME}:v1"
else
  # Fallback imperative cleanup when Terraform state is absent
  gcloud run services delete "${SERVICE_NAME}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --quiet || echo "Cloud Run service '${SERVICE_NAME}' not found or already deleted."

  gcloud artifacts repositories delete "${AR_REPO}" \
    --location="${REGION}" \
    --project="${PROJECT_ID}" \
    --quiet || echo "Artifact Registry repo '${AR_REPO}' not found or already deleted."
fi

# 4. Optional: delete Model Armor template
if [[ "${INCLUDE_MODEL_ARMOR}" == "true" ]]; then
  gcloud model-armor templates delete "${MA_TEMPLATE}" \
    --location="${MA_LOCATION}" \
    --project="${PROJECT_ID}" \
    --quiet || echo "Model Armor template '${MA_TEMPLATE}' not found."
fi

# 5. Optional: delete BigQuery dataset
if [[ "${INCLUDE_BQ}" == "true" ]]; then
  bq rm -r -f -d "${PROJECT_ID}:${BQ_DATASET_NAME}" || true
fi

echo "=== Teardown complete. Verify with ./scripts/check_idle_resources.sh ==="

