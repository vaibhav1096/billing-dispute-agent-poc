output "artifact_registry_repo_url" {
  description = "Regional Artifact Registry Docker repository path."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app_repo.repository_id}"
}

output "runtime_service_account_email" {
  description = "Dedicated keyless Cloud Run runtime Service Account email."
  value       = google_service_account.runtime_sa.email
}

output "cloud_run_service_name" {
  description = "Deployed Cloud Run v2 service name."
  value       = google_cloud_run_v2_service.agent_service.name
}

output "cloud_run_service_url" {
  description = "IAM-protected Cloud Run v2 HTTPS endpoint URL."
  value       = google_cloud_run_v2_service.agent_service.uri
}

output "secret_manager_secret_id" {
  description = "Secret Manager secret ID for synthetic BILLING_API_TOKEN."
  value       = google_secret_manager_secret.billing_api_token.secret_id
}

output "bigquery_memories_table_id" {
  description = "Serverless BigQuery table storing DLP-redacted vendor dispute memories."
  value       = "${var.project_id}.${var.bq_dataset}.${google_bigquery_table.vendor_dispute_memories.table_id}"
}

