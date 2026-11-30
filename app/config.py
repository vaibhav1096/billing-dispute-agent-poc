"""Typed non-secret runtime configuration loaded via environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    """Non-secret configuration for the billing dispute agent.

    GCP authentication uses ADC locally or the attached Service Account on Cloud Run.
    Application secrets live exclusively in Google Cloud Secret Manager.
    """

    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    google_genai_use_vertexai: bool = Field(default=True, alias="GOOGLE_GENAI_USE_VERTEXAI")
    google_cloud_project: str = Field(default="", alias="GOOGLE_CLOUD_PROJECT")
    google_cloud_location: str = Field(default="global", alias="GOOGLE_CLOUD_LOCATION")
    gcp_region: str = Field(default="us-central1", alias="GCP_REGION")
    model_armor_location: str = Field(default="us-central1", alias="MODEL_ARMOR_LOCATION")
    model_armor_template_id: str = Field(
        default="billing-dispute-guardrail", alias="MODEL_ARMOR_TEMPLATE_ID"
    )
    bq_dataset: str = Field(default="billing_agent_poc", alias="BQ_DATASET")
    bq_telemetry_table: str = Field(default="eval_turn_telemetry", alias="BQ_TELEMETRY_TABLE")
    fast_model: str = Field(default="gemini-3-flash-preview", alias="FAST_MODEL")
    reasoning_model: str = Field(default="gemini-3.1-pro-preview", alias="REASONING_MODEL")
    billing_api_token_secret_name: str = Field(
        default="billing-api-token", alias="BILLING_API_TOKEN_SECRET_NAME"
    )
    run_version: str = Field(default="v0", alias="RUN_VERSION")
    hitl_credit_threshold_usd: float = Field(default=500.0, alias="HITL_CREDIT_THRESHOLD_USD")
    enable_bq_analytics_plugin: bool = Field(default=False, alias="ENABLE_BQ_ANALYTICS_PLUGIN")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings."""
    return Settings()

