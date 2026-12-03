"""Non-secret runtime configuration for the production v1 billing dispute agent.

All secrets (such as BILLING_API_TOKEN) are stored exclusively in Google Cloud Secret
Manager and never placed in `.env`. GCP APIs authenticate via keyless ADC locally or
the attached Service Account on Cloud Run.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    """Typed non-secret configuration loaded from environment variables or local `.env`."""

    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    google_genai_use_vertexai: bool = Field(default=True, alias="GOOGLE_GENAI_USE_VERTEXAI")
    google_cloud_project: str = Field(default="", alias="GOOGLE_CLOUD_PROJECT")
    # Vertex AI Gemini 3 / 3.1 models are served via the global endpoint.
    google_cloud_location: str = Field(default="global", alias="GOOGLE_CLOUD_LOCATION")
    # Regional services (Cloud Run, BigQuery).
    gcp_region: str = Field(default="us-central1", alias="GCP_REGION")
    # Model Armor regional endpoint.
    model_armor_location: str = Field(default="us-central1", alias="MODEL_ARMOR_LOCATION")
    model_armor_template_id: str = Field(
        default="billing-dispute-guardrail", alias="MODEL_ARMOR_TEMPLATE_ID"
    )
    bq_dataset: str = Field(default="billing_agent_poc", alias="BQ_DATASET")
    bq_telemetry_table: str = Field(default="agent_events", alias="BQ_TELEMETRY_TABLE")

    # Verified Gemini model IDs on Vertex AI global endpoint.
    fast_model: str = Field(default="gemini-3-flash-preview", alias="FAST_MODEL")
    reasoning_model: str = Field(default="gemini-3.1-pro-preview", alias="REASONING_MODEL")

    # Secret Manager secret name (never the secret value itself).
    billing_api_token_secret_name: str = Field(
        default="billing-api-token", alias="BILLING_API_TOKEN_SECRET_NAME"
    )

    # Runtime tagging, HITL governance, caching, and loop caps.
    run_version: str = Field(default="v1", alias="RUN_VERSION")
    hitl_credit_threshold_usd: float = Field(default=500.0, alias="HITL_CREDIT_THRESHOLD_USD")
    context_cache_min_tokens: int = Field(default=4096, alias="CONTEXT_CACHE_MIN_TOKENS")
    context_cache_ttl_seconds: int = Field(default=600, alias="CONTEXT_CACHE_TTL_SECONDS")
    context_cache_intervals: int = Field(default=10, alias="CONTEXT_CACHE_INTERVALS")
    max_tool_calls_per_turn: int = Field(default=12, alias="MAX_TOOL_CALLS_PER_TURN")

    # Zero-idle-cost persistent session & memory backend settings.
    # Supports local SQLite (`sqlite`) or serverless on-demand BigQuery (`bigquery`).
    session_backend: Literal["sqlite", "bigquery"] = Field(
        default="sqlite", alias="SESSION_BACKEND"
    )
    session_db_path: str = Field(
        default=str(REPO_ROOT / ".adk_sessions.db"), alias="SESSION_DB_PATH"
    )
    bq_memories_table: str = Field(
        default="vendor_dispute_memories", alias="BQ_MEMORIES_TABLE"
    )
    # Local Layer 2 policy corpus directory.
    policies_dir: Path = Field(default=REPO_ROOT / "data" / "policies", alias="POLICIES_DIR")

    # Feature flags (allow clean offline deterministic testing & zero-idle defaults).
    # Default to Gemini 3 implicit prefix caching ($0 storage, zero orphan caches);
    # opt in to explicit ContextCacheConfig via env var for long multi-turn sessions.
    enable_explicit_context_cache: bool = Field(
        default=False, alias="ENABLE_EXPLICIT_CONTEXT_CACHE"
    )
    enable_model_armor: bool = Field(default=True, alias="ENABLE_MODEL_ARMOR")
    enable_cloud_dlp: bool = Field(default=False, alias="ENABLE_CLOUD_DLP")
    enable_async_memory: bool = Field(default=True, alias="ENABLE_ASYNC_MEMORY")
    enable_cloud_trace: bool = Field(default=False, alias="ENABLE_CLOUD_TRACE")
    enable_bq_analytics_plugin: bool = Field(default=False, alias="ENABLE_BQ_ANALYTICS_PLUGIN")
    require_billing_api_token: bool = Field(default=True, alias="REQUIRE_BILLING_API_TOKEN")

    @field_validator("context_cache_ttl_seconds")
    @classmethod
    def _enforce_zero_idle_cache_ttl(cls, value: int) -> int:
        """Enforce AGENTS.md zero-idle-cost guardrail: ContextCacheConfig ttl_seconds <= 600."""
        if value <= 0 or value > 600:
            raise ValueError(
                f"context_cache_ttl_seconds must be between 1 and 600 (got {value})."
            )
        return value

    @field_validator("context_cache_min_tokens")
    @classmethod
    def _enforce_cache_min_tokens(cls, value: int) -> int:
        if value < 0:
            raise ValueError("context_cache_min_tokens must be >= 0.")
        return value

    @property
    def model_armor_template_name(self) -> str:
        """Full resource path for the regional Model Armor template."""
        if not self.google_cloud_project or not self.model_armor_template_id:
            return ""
        return (
            f"projects/{self.google_cloud_project}/locations/{self.model_armor_location}"
            f"/templates/{self.model_armor_template_id}"
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings."""
    return Settings()


def reset_settings_cache() -> None:
    """Clear cached settings (useful in tests when overriding env vars)."""
    get_settings.cache_clear()

