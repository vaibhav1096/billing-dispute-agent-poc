variable "project_id" {
  description = "Target Google Cloud project ID (pass via -var or gitignored terraform.tfvars)."
  type        = string
}

variable "region" {
  description = "Primary GCP region for Artifact Registry, Cloud Run, and BigQuery."
  type        = string
  default     = "us-central1"
}

variable "vertex_location" {
  description = "Vertex AI endpoint location for Gemini 3 / 3.1 models."
  type        = string
  default     = "global"
}

variable "model_armor_location" {
  description = "Regional endpoint for Google Cloud Model Armor."
  type        = string
  default     = "us-central1"
}

variable "model_armor_template_id" {
  description = "Model Armor template ID for prompt and PDF sanitization."
  type        = string
  default     = "billing-dispute-guardrail"
}

variable "bq_dataset" {
  description = "BigQuery dataset ID containing synthetic billing tables and telemetry views."
  type        = string
  default     = "billing_agent_poc"
}

variable "bq_telemetry_table" {
  description = "BigQuery telemetry table ID."
  type        = string
  default     = "agent_events"
}

variable "fast_model" {
  description = "Fast Gemini model ID for coordinator triage, retrieval, and fast-path routing."
  type        = string
  default     = "gemini-3-flash-preview"
}

variable "reasoning_model" {
  description = "Reasoning Gemini model ID strictly for ambiguous multi-clause contract adjudication."
  type        = string
  default     = "gemini-3.1-pro-preview"
}

variable "artifact_registry_repo" {
  description = "Artifact Registry Docker repository ID."
  type        = string
  default     = "billing-agent-repo"
}

variable "cloud_run_service_name" {
  description = "Cloud Run v2 service name."
  type        = string
  default     = "billing-dispute-agent"
}

variable "container_image" {
  description = "Full Artifact Registry container image URI to deploy to Cloud Run v2."
  type        = string
}

variable "hitl_credit_threshold_usd" {
  description = "Dollar threshold strictly above which credit memos require HITL confirmation."
  type        = number
  default     = 500.0
}

variable "bq_memories_table" {
  description = "Serverless BigQuery table storing DLP-scrubbed async vendor dispute memories."
  type        = string
  default     = "vendor_dispute_memories"
}

variable "billing_api_token_secret_name" {
  description = "Google Cloud Secret Manager secret ID storing the synthetic billing API token."
  type        = string
  default     = "billing-api-token"
}

