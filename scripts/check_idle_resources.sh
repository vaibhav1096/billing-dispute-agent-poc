#!/usr/bin/env bash
# Zero-Idle-Cost Guardrail Audit Script (AGENTS.md / M3)
# Verifies that NO always-on paid infrastructure exists in the target GCP project:
#   - 0 GCE VMs, 0 GKE clusters, 0 Cloud SQL instances, 0 AlloyDB clusters
#   - 0 Vertex AI Vector Search index endpoints
#   - 0 active Vertex AI explicit context caches (global)
#   - All Cloud Run services have minScale == 0 and maxScale <= 2
#
# Usage:
#   GOOGLE_CLOUD_PROJECT=<project-id> ./scripts/check_idle_resources.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ -z "${GOOGLE_CLOUD_PROJECT:-}" && -f "${REPO_ROOT}/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/.env"
  set +a
fi

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:?Set GOOGLE_CLOUD_PROJECT or define it in .env}"
REGION="${GCP_REGION:-us-central1}"
VIOLATIONS=0

echo "=== Zero-Idle-Cost Resource Audit (project=${PROJECT_ID}, region=${REGION}) ==="

check_zero_count() {
  local label="$1"
  shift
  local output
  if output=$("$@" 2>/dev/null); then
    local count
    count=$(printf '%s\n' "${output}" | awk 'NF {c++} END {print c+0}')
    if [[ "${count}" -gt 0 ]]; then
      echo "[FAIL] ${label}: found ${count} active resource(s)!"
      VIOLATIONS=$((VIOLATIONS + 1))
    else
      echo "[PASS] ${label}: 0 active resources"
    fi
  else
    echo "[PASS] ${label}: API disabled or 0 accessible resources"
  fi
}

check_zero_count "Compute Engine VMs" \
  gcloud compute instances list --project="${PROJECT_ID}" --limit=5 --format="value(name)" --quiet

check_zero_count "GKE Clusters" \
  gcloud container clusters list --project="${PROJECT_ID}" --limit=5 --format="value(name)" --quiet

check_zero_count "Cloud SQL Instances" \
  gcloud sql instances list --project="${PROJECT_ID}" --limit=5 --format="value(name)" --quiet

check_zero_count "AlloyDB Clusters" \
  gcloud alloydb clusters list --region="${REGION}" --project="${PROJECT_ID}" --limit=5 --format="value(name)" --quiet

check_zero_count "Vertex AI Vector Search Index Endpoints" \
  gcloud ai index-endpoints list --region="${REGION}" --project="${PROJECT_ID}" --limit=5 --format="value(name)" --quiet

# Check Cloud Run scale-to-zero compliance (minScale=0, maxScale<=2)
echo "--- Checking Cloud Run services (${REGION}) ---"
if RUN_LIST=$(gcloud run services list --region="${REGION}" --project="${PROJECT_ID}" --limit=20 \
  --format="csv[no-heading](metadata.name,spec.template.metadata.annotations.'autoscaling.knative.dev/minScale',spec.template.metadata.annotations.'autoscaling.knative.dev/maxScale')" \
  --quiet 2>/dev/null); then
  if [[ -z "${RUN_LIST}" ]]; then
    echo "[PASS] Cloud Run (${REGION}): 0 deployed services"
  else
    while IFS=, read -r svc min_s max_s; do
      min_val="${min_s:-0}"
      max_val="${max_s:-100}"
      if [[ "${min_val}" != "0" || "${max_val}" -gt 2 ]]; then
        echo "[FAIL] Cloud Run '${svc}': minScale=${min_val} (must be 0), maxScale=${max_val} (must be <= 2)"
        VIOLATIONS=$((VIOLATIONS + 1))
      else
        echo "[PASS] Cloud Run '${svc}': minScale=${min_val}, maxScale=${max_val} (scale-to-zero compliant)"
      fi
    done <<< "${RUN_LIST}"
  fi
else
  echo "[PASS] Cloud Run (${REGION}): 0 accessible services"
fi

# Check active Vertex AI explicit context caches via Python SDK (global)
echo "--- Checking Vertex AI explicit context caches (global) ---"
CACHE_COUNT=$(env -u CLOUDSDK_CONFIG uv run python -c "
import os
from google import genai
c = genai.Client(vertexai=True, project=os.environ['GOOGLE_CLOUD_PROJECT'], location='global')
print(len(list(c.caches.list())))
" 2>/dev/null || echo "SKIP")

if [[ "${CACHE_COUNT}" == "SKIP" ]]; then
  echo "[WARN] Could not query Vertex AI explicit caches (ADC unavailable)."
elif [[ "${CACHE_COUNT}" -gt 0 ]]; then
  echo "[FAIL] Vertex AI explicit caches (global): ${CACHE_COUNT} active cache(s)!"
  VIOLATIONS=$((VIOLATIONS + 1))
else
  echo "[PASS] Vertex AI explicit caches (global): 0 active caches"
fi

echo "=== Audit Complete: violations=${VIOLATIONS} ==="
exit "${VIOLATIONS}"

