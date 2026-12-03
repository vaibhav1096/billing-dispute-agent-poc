# =============================================================================
# Production Zero-Idle-Cost Infrastructure (M3 / Option A: Pure Cloud Run)
# - Artifact Registry Docker repository
# - Dedicated keyless Cloud Run runtime Service Account (zero SA JSON keys)
# - Strictly least-privilege IAM roles (dataset-scoped BigQuery read-only)
# - Cloud Run v2 service with min_instance_count=0, max_instance_count=2,
#   IAM-protected (zero allUsers / allAuthenticatedUsers bindings)
# =============================================================================

resource "google_artifact_registry_repository" "app_repo" {
  location      = var.region
  repository_id = var.artifact_registry_repo
  description   = "Container images for billing-dispute-agent-poc"
  format        = "DOCKER"

  cleanup_policies {
    id     = "keep-recent-images"
    action = "KEEP"
    most_recent_versions {
      keep_count = 3
    }
  }
}

# Dedicated keyless runtime Service Account for Cloud Run (zero downloadable keys)
resource "google_service_account" "runtime_sa" {
  account_id   = "billing-agent-runtime"
  display_name = "Billing Dispute Agent Cloud Run Runtime"
  description  = "Least-privilege keyless runtime identity for billing-dispute-agent Cloud Run service."
}

# Project-level runtime roles strictly required by v1 inference, guardrails, jobs & observability
locals {
  runtime_project_roles = toset([
    "roles/aiplatform.user",
    "roles/modelarmor.user",
    "roles/bigquery.jobUser",
    "roles/cloudtrace.agent",
    "roles/logging.logWriter",
  ])
}

resource "google_project_iam_member" "runtime_project_roles" {
  for_each = local.runtime_project_roles
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.runtime_sa.email}"
}

# Dataset-scoped BigQuery read-only role (app/server.py only reads synthetic billing tables)
resource "google_bigquery_dataset_iam_member" "runtime_bq_dataset_viewer" {
  project    = var.project_id
  dataset_id = var.bq_dataset
  role       = "roles/bigquery.dataViewer"
  member     = "serviceAccount:${google_service_account.runtime_sa.email}"
}

# Cloud Run v2 service: scale-to-zero (min=0, max=2), IAM-protected (no allUsers)
resource "google_cloud_run_v2_service" "agent_service" {
  name                = var.cloud_run_service_name
  location            = var.region
  deletion_protection = false
  ingress             = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.runtime_sa.email
    timeout         = "120s"

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      image = var.container_image

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }

      startup_probe {
        http_get {
          path = "/healthz"
          port = 8080
        }
        initial_delay_seconds = 5
        period_seconds        = 5
        failure_threshold     = 12
        timeout_seconds       = 3
      }

      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = "TRUE"
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = var.vertex_location
      }
      env {
        name  = "GCP_REGION"
        value = var.region
      }
      env {
        name  = "MODEL_ARMOR_LOCATION"
        value = var.model_armor_location
      }
      env {
        name  = "MODEL_ARMOR_TEMPLATE_ID"
        value = var.model_armor_template_id
      }
      env {
        name  = "BQ_DATASET"
        value = var.bq_dataset
      }
      env {
        name  = "BQ_TELEMETRY_TABLE"
        value = var.bq_telemetry_table
      }
      env {
        name  = "FAST_MODEL"
        value = var.fast_model
      }
      env {
        name  = "REASONING_MODEL"
        value = var.reasoning_model
      }
      env {
        name  = "RUN_VERSION"
        value = "v1"
      }
      env {
        name  = "HITL_CREDIT_THRESHOLD_USD"
        value = tostring(var.hitl_credit_threshold_usd)
      }
      env {
        name  = "ENABLE_EXPLICIT_CONTEXT_CACHE"
        value = "false"
      }
      env {
        name  = "ENABLE_CLOUD_TRACE"
        value = "true"
      }
      env {
        name  = "SESSION_DB_PATH"
        value = "/tmp/adk_sessions.db"
      }
    }
  }

  depends_on = [
    google_artifact_registry_repository.app_repo,
    google_project_iam_member.runtime_project_roles,
    google_bigquery_dataset_iam_member.runtime_bq_dataset_viewer,
  ]
}

