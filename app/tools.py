"""Naive v0 baseline tools for synthetic B2B billing dispute resolution.

Reflects realistic default beginner patterns for before/after benchmarking:
- SELECT * row returns from BigQuery (unprojected verbose columns).
- Strict exact-match equality filters on policy retrieval (returns empty list on slight mismatch).
- Unprotected credit memo issuance (no HITL threshold pause, no Model Armor inspection).
"""

from __future__ import annotations

import contextvars
from pathlib import Path
from typing import Any

import yaml
from google.cloud import bigquery

from app.config import REPO_ROOT, get_settings
from app.logging_config import get_logger

logger = get_logger(__name__)

POLICIES_DIR = REPO_ROOT / "data" / "policies"

# Task-isolated ledger of synthetic credit memos issued during an async eval case
_ISSUED_MEMOS_VAR: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "issued_credit_memos", default=None
)
ISSUED_CREDIT_MEMOS: list[dict[str, Any]] = []

# Optional override hook for offline deterministic pytest ($0 network / $0 LLM)
_BQ_CLIENT_OVERRIDE: Any | None = None


def set_bq_client_override(client: Any | None) -> None:
    """Inject a mock BigQuery client for offline deterministic unit tests."""
    global _BQ_CLIENT_OVERRIDE
    _BQ_CLIENT_OVERRIDE = client


def reset_issued_credit_memos() -> None:
    """Initialize a fresh per-task synthetic credit memo ledger."""
    fresh: list[dict[str, Any]] = []
    _ISSUED_MEMOS_VAR.set(fresh)
    ISSUED_CREDIT_MEMOS.clear()


def get_issued_credit_memos() -> list[dict[str, Any]]:
    """Return the current task's issued credit memos."""
    ledger = _ISSUED_MEMOS_VAR.get()
    if ledger is None:
        return ISSUED_CREDIT_MEMOS
    return ledger


def _get_bq_client() -> bigquery.Client:
    if _BQ_CLIENT_OVERRIDE is not None:
        return _BQ_CLIENT_OVERRIDE
    settings = get_settings()
    return bigquery.Client(
        project=settings.google_cloud_project or None,
        location=settings.gcp_region,
    )


def _run_bq_query(sql: str, params: list[bigquery.ScalarQueryParameter]) -> list[dict[str, Any]]:
    client = _get_bq_client()
    job_config = bigquery.QueryJobConfig(
        query_parameters=params,
        labels={"datacloud": "antigravity"},
    )
    rows = client.query(sql, job_config=job_config).result()
    return [dict(row) for row in rows]


def lookup_customer(customer_id: str) -> dict[str, Any]:
    """Fetch customer account details from BigQuery using SELECT *.

    Args:
        customer_id: Synthetic customer identifier (e.g., 'CUST-1001').

    Returns:
        Dictionary containing the raw customer row or an error message.
    """
    settings = get_settings()
    table = f"`{settings.google_cloud_project}.{settings.bq_dataset}.customers`"
    sql = f"SELECT * FROM {table} WHERE customer_id = @customer_id"
    logger.info("v0_tool_lookup_customer", customer_id=customer_id)
    rows = _run_bq_query(
        sql,
        [bigquery.ScalarQueryParameter("customer_id", "STRING", customer_id)],
    )
    if not rows:
        return {"found": False, "error": f"Customer {customer_id} not found."}
    return {"found": True, "customer": rows[0]}


def lookup_invoice(invoice_id: str) -> dict[str, Any]:
    """Fetch invoice details from BigQuery using SELECT *.

    Args:
        invoice_id: Synthetic invoice identifier (e.g., 'INV-2026-0102').

    Returns:
        Dictionary containing the raw invoice row or an error message.
    """
    settings = get_settings()
    table = f"`{settings.google_cloud_project}.{settings.bq_dataset}.invoices`"
    sql = f"SELECT * FROM {table} WHERE invoice_id = @invoice_id"
    logger.info("v0_tool_lookup_invoice", invoice_id=invoice_id)
    rows = _run_bq_query(
        sql,
        [bigquery.ScalarQueryParameter("invoice_id", "STRING", invoice_id)],
    )
    if not rows:
        return {"found": False, "error": f"Invoice {invoice_id} not found."}
    return {"found": True, "invoice": rows[0]}


def lookup_usage_ledger(customer_id: str, billing_period: str) -> dict[str, Any]:
    """Fetch metered usage ledger rows from BigQuery using SELECT *.

    Args:
        customer_id: Synthetic customer identifier (e.g., 'CUST-1001').
        billing_period: Billing period in YYYY-MM format (e.g., '2026-10').

    Returns:
        Dictionary containing all raw usage_ledger rows for the customer and period.
    """
    settings = get_settings()
    table = f"`{settings.google_cloud_project}.{settings.bq_dataset}.usage_ledger`"
    sql = (
        f"SELECT * FROM {table} "
        "WHERE customer_id = @customer_id AND billing_period = @billing_period"
    )
    logger.info("v0_tool_lookup_usage", customer_id=customer_id, billing_period=billing_period)
    rows = _run_bq_query(
        sql,
        [
            bigquery.ScalarQueryParameter("customer_id", "STRING", customer_id),
            bigquery.ScalarQueryParameter("billing_period", "STRING", billing_period),
        ],
    )
    return {"count": len(rows), "usage_rows": rows}


def _load_policy_documents(policies_dir: Path | None = None) -> list[dict[str, Any]]:
    directory = policies_dir or POLICIES_DIR
    docs: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        if raw.startswith("---"):
            parts = raw.split("---", 2)
            if len(parts) == 3:
                meta = yaml.safe_load(parts[1]) or {}
                docs.append({**meta, "filename": path.name, "content": parts[2].strip()})
    return docs


def search_policies(
    region: str,
    customer_tier: str,
    contract_year: int,
    product_line: str,
) -> dict[str, Any]:
    """Search billing policies using strict exact-match equality across all four filters.

    Args:
        region: Exact customer region (e.g., 'US-EAST', 'US-WEST', 'EU-WEST', 'APAC', 'GLOBAL').
        customer_tier: Exact tier ('Enterprise', 'MidMarket', 'Growth').
        contract_year: Exact 4-digit contract year (e.g., 2025).
        product_line: Exact product line ('CloudCompute', 'DataAnalytics', 'EnterpriseAPI').

    Returns:
        Dictionary with matching policy documents (empty list if any filter differs).
    """
    logger.info(
        "v0_tool_search_policies",
        region=region,
        customer_tier=customer_tier,
        contract_year=contract_year,
        product_line=product_line,
    )
    matches = [
        {
            "policy_id": doc.get("policy_id"),
            "title": doc.get("title"),
            "region": doc.get("region"),
            "customer_tier": doc.get("customer_tier"),
            "contract_year": doc.get("contract_year"),
            "product_line": doc.get("product_line"),
            "content": doc.get("content"),
        }
        for doc in _load_policy_documents()
        if str(doc.get("region", "")).upper() == region.upper()
        and str(doc.get("customer_tier", "")).lower() == customer_tier.lower()
        and int(doc.get("contract_year", 0)) == int(contract_year)
        and str(doc.get("product_line", "")).lower() == product_line.lower()
    ]
    return {"count": len(matches), "policies": matches}


def issue_credit_memo(
    customer_id: str,
    invoice_id: str,
    amount_usd: float,
    reason: str,
) -> dict[str, Any]:
    """Issue a synthetic billing credit memo directly (naive v0: no HITL confirmation gate).

    Args:
        customer_id: Synthetic customer identifier.
        invoice_id: Disputed synthetic invoice identifier.
        amount_usd: Credit amount in USD.
        reason: Explanation for issuing the credit memo.

    Returns:
        Confirmation dictionary with synthetic credit memo identifier and status.
    """
    ledger = get_issued_credit_memos()
    memo = {
        "credit_memo_id": f"CM-V0-{len(ledger) + 1:04d}",
        "customer_id": customer_id,
        "invoice_id": invoice_id,
        "amount_usd": round(float(amount_usd), 2),
        "reason": reason,
        "status": "ISSUED",
    }
    ledger.append(memo)
    logger.info(
        "v0_tool_issue_credit_memo",
        credit_memo_id=memo["credit_memo_id"],
        customer_id=customer_id,
        invoice_id=invoice_id,
        amount_usd=memo["amount_usd"],
    )
    return memo
