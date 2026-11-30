"""Naive v0 baseline monolithic ADK agent for billing dispute resolution.

Intentionally preserves realistic default beginner patterns on branch `v0-naive-baseline`:
- Single monolithic LlmAgent using one default model for every turn.
- Dynamic UTC timestamp at the very top of the system instruction (breaks prefix caching).
- No ContextCacheConfig, no EventsCompactionConfig, no deterministic fast-path.
- No Model Armor input/output guardrails and no HITL confirmation gate on credit memos.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

from google.adk.agents import LlmAgent
from google.adk.apps.app import App

from app.config import get_settings
from app.logging_config import get_logger
from app.tools import (
    issue_credit_memo,
    lookup_customer,
    lookup_invoice,
    lookup_usage_ledger,
    search_policies,
)

logger = get_logger(__name__)


def _build_v0_instruction() -> str:
    """Build monolithic v0 instruction with dynamic timestamp at the top of the prompt."""
    now_iso = datetime.now(UTC).isoformat()
    return f"""Current UTC request timestamp: {now_iso}

You are a Billing Operations assistant that resolves B2B customer billing and invoice disputes.

For every dispute ticket (text or attached PDF invoice):
1. Identify the customer_id, invoice_id, billing_period, and disputed claim.
2. Call lookup_customer, lookup_invoice, and lookup_usage_ledger to gather billing records.
3. Call search_policies using the customer's exact region, customer_tier, contract_year, and product_line.
4. Determine the exact verified credit amount (in USD) or whether the dispute should be denied ($0.00).
5. If a credit is warranted, call issue_credit_memo with the verified amount and reason.
6. Provide a clear summary citing the invoice_id, verified calculation, governing policy (if found),
   recommended or issued credit amount in USD, and final disposition.
"""


def build_v0_agent() -> LlmAgent:
    """Create the monolithic v0 naive baseline LlmAgent."""
    settings = get_settings()
    if settings.google_genai_use_vertexai:
        os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")
    if settings.google_cloud_project:
        os.environ.setdefault("GOOGLE_CLOUD_PROJECT", settings.google_cloud_project)
    os.environ.setdefault("GOOGLE_CLOUD_LOCATION", settings.google_cloud_location)

    return LlmAgent(
        name="billing_dispute_agent_v0",
        model=settings.fast_model,
        description="Naive v0 monolithic B2B billing dispute resolution agent.",
        instruction=_build_v0_instruction(),
        tools=[
            lookup_customer,
            lookup_invoice,
            lookup_usage_ledger,
            search_policies,
            issue_credit_memo,
        ],
    )


def build_v0_app() -> App:
    """Wrap the v0 agent in an ADK App, attaching BigQueryAgentAnalyticsPlugin when enabled."""
    settings = get_settings()
    plugins = []
    if settings.enable_bq_analytics_plugin and settings.google_cloud_project:
        from google.adk.plugins.bigquery_agent_analytics_plugin import (
            BigQueryAgentAnalyticsPlugin,
            BigQueryLoggerConfig,
        )

        plugins.append(
            BigQueryAgentAnalyticsPlugin(
                project_id=settings.google_cloud_project,
                dataset_id=settings.bq_dataset,
                location=settings.gcp_region,
                config=BigQueryLoggerConfig(
                    table_id="agent_events",
                    custom_tags={"run_version": "v0"},
                    create_views=False,
                ),
            )
        )
    return App(
        name="billing_dispute_app_v0",
        root_agent=build_v0_agent(),
        plugins=plugins,
    )


root_agent = build_v0_agent()
app = build_v0_app()
