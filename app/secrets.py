"""Google Cloud Secret Manager loader for synthetic application secrets (`BILLING_API_TOKEN`).

Authentication split (AGENTS.md):
- GCP APIs (Vertex AI, BigQuery, Model Armor, DLP, Secret Manager): strictly keyless via
  ADC locally or the attached Cloud Run Service Account (`billing-agent-runtime`).
- Application secrets (`BILLING_API_TOKEN`): stored exclusively in Google Cloud Secret
  Manager, mounted into Cloud Run via `secret_key_ref` or accessed via
  `SecretManagerServiceClient` — never committed to `.env` or Git.
"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Any, Literal

from app.config import get_settings
from app.logging_config import get_logger

logger = get_logger("app.secrets")

SecretSource = Literal["test_override", "env_mount", "secret_manager_api", "unavailable"]

_SECRET_CLIENT_OVERRIDE: Any | None = None
_TOKEN_OVERRIDE: str | None = None


def set_secret_manager_client(client: Any | None) -> None:
    """Inject a mock SecretManagerServiceClient for offline unit tests."""
    global _SECRET_CLIENT_OVERRIDE
    _SECRET_CLIENT_OVERRIDE = client
    _fetch_secret_from_gcp.cache_clear()


def set_billing_api_token_override(token: str | None) -> None:
    """Inject a synthetic token fixture in offline unit tests (never logs the token)."""
    global _TOKEN_OVERRIDE
    _TOKEN_OVERRIDE = token
    _fetch_secret_from_gcp.cache_clear()


@lru_cache(maxsize=4)
def _fetch_secret_from_gcp(project_id: str, secret_name: str, version: str = "latest") -> str:
    """Access a secret version from Google Cloud Secret Manager via keyless ADC / attached SA."""
    if _SECRET_CLIENT_OVERRIDE is not None:
        client = _SECRET_CLIENT_OVERRIDE
    else:
        from google.cloud import secretmanager_v1

        client = secretmanager_v1.SecretManagerServiceClient()

    resource_name = f"projects/{project_id}/secrets/{secret_name}/versions/{version}"
    response = client.access_secret_version(request={"name": resource_name})
    return response.payload.data.decode("utf-8").strip()


def get_billing_api_token() -> tuple[str | None, SecretSource]:
    """Resolve `BILLING_API_TOKEN` from test override, Cloud Run secret mount, or Secret Manager.

    Returns:
        `(token_value, source)` — never logs the raw secret value.
    """
    if _TOKEN_OVERRIDE is not None:
        return _TOKEN_OVERRIDE, "test_override"

    # Cloud Run `secret_key_ref` mounts the Secret Manager value into this runtime env var.
    env_val = os.environ.get("BILLING_API_TOKEN", "").strip()
    if env_val:
        return env_val, "env_mount"

    settings = get_settings()
    project_id = settings.google_cloud_project
    secret_name = settings.billing_api_token_secret_name
    if not project_id or not secret_name:
        return None, "unavailable"

    try:
        token = _fetch_secret_from_gcp(project_id, secret_name)
        if token:
            return token, "secret_manager_api"
        return None, "unavailable"
    except Exception as exc:
        logger.warning(
            "secret_manager_access_failed",
            secret_name=secret_name,
            error_type=type(exc).__name__,
        )
        return None, "unavailable"


def verify_billing_api_token() -> tuple[bool, SecretSource]:
    """Check whether a non-empty synthetic `BILLING_API_TOKEN` is loaded and valid."""
    token, source = get_billing_api_token()
    is_valid = bool(token and len(token) >= 8)
    return is_valid, source

