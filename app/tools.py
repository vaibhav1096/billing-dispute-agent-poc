"""Production v1 billing tools with Pydantic schemas, projected SQL, progressive relaxation, and HITL gate.

Implements:
1. `lookup_invoice_summary` — Compact projected BigQuery join (NO `SELECT *`, NO `tax_id`,
   NO `billing_contact_email`), enforcing strict tenant ownership.
2. `verify_three_way_match` — Deterministic Python fast-path resolving duplicate invoices,
   quantity overbills, unit-price overcharges, and exact-match denials in 1 call.
3. `search_billing_policies` — Layer 2 local disk policy index over `data/policies/*.md`
   with deterministic progressive filter relaxation (`EXACT` -> `RELAXED_CONTRACT_YEAR` ->
   `RELAXED_REGION_TO_GLOBAL` -> `RELAXED_YEAR_AND_REGION_TO_GLOBAL` -> keyword fallback).
4. `issue_billing_credit_memo` — Wrapped with ADK `FunctionTool(..., require_confirmation=...)`
   so any credit strictly exceeding `$500.00` pauses for Finance Manager HITL confirmation.
"""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from google.adk.tools import FunctionTool
from google.adk.tools.tool_context import ToolContext
from pydantic import ValidationError

from app.config import get_settings
from app.logging_config import get_logger
from app.observability import traced_span
from app.schemas import (
    CreditMemoInput,
    CreditMemoOutput,
    InvoiceSummaryInput,
    InvoiceSummaryOutput,
    PolicyMatch,
    PolicySearchInput,
    PolicySearchOutput,
    ThreeWayMatchInput,
    ThreeWayMatchOutput,
)
from app.secrets import verify_billing_api_token

logger = get_logger("app.tools")

# Keywords indicating a dispute requires Layer 2 policy / multi-clause adjudication
# rather than pure metered three-way arithmetic.
_CONTRACT_CLAUSE_KEYWORDS = (
    "late payment fee",
    "late fee",
    "uptime",
    "sla",
    "burst overage",
    "cancellation fee",
    "egress",
    "dr drill",
    "upgrade",
    "prorat",
    "rebate",
    "commit",
    "stacking",
    "bundle",
    "overage",
    "multiplier",
    "rollover",
    "renewal",
    "promo",
)

# ---------------------------------------------------------------------------
# Injectable Data Repository (BigQuery in prod; InMemory in offline pytest)
# ---------------------------------------------------------------------------


class BillingDataRepository(Protocol):
    """Abstract read repository for projected billing records."""

    def fetch_invoice_bundle(self, invoice_id: str) -> dict[str, Any] | None:
        """Fetch projected invoice + customer + ledger + duplicate-reference fields."""


class BigQueryBillingRepository:
    """Projected BigQuery repository (never uses SELECT *, never fetches PII fields)."""

    def __init__(self, project_id: str, dataset_id: str, location: str) -> None:
        self._project_id = project_id
        self._dataset_id = dataset_id
        self._location = location
        self._client: Any | None = None

    def _get_client(self) -> Any:
        if self._client is None:
            from google.cloud import bigquery

            self._client = bigquery.Client(
                project=self._project_id,
                location=self._location,
            )
        return self._client

    def fetch_invoice_bundle(self, invoice_id: str) -> dict[str, Any] | None:
        """Execute a single projected parameterized JOIN across invoices, customers, and usage_ledger."""
        from google.cloud import bigquery

        ds = f"`{self._project_id}.{self._dataset_id}`"
        sql = f"""
        SELECT
            i.invoice_id,
            i.customer_id,
            i.billing_period,
            i.issue_date,
            i.due_date,
            i.product_line,
            i.line_item_description,
            i.quantity_billed,
            i.unit_price_usd,
            i.billed_amount_usd,
            i.status AS invoice_status,
            i.duplicate_of_invoice_id,
            i.internal_audit_notes,
            dup.status AS duplicate_invoice_status,
            dup.billed_amount_usd AS duplicate_invoice_billed_usd,
            dup.customer_id AS duplicate_invoice_customer_id,
            c.company_name,
            c.region,
            c.customer_tier,
            c.contract_year,
            c.payment_terms_days,
            c.annual_commit_usd,
            c.ytd_spend_usd,
            c.sla_credit_cap_pct,
            c.notes AS customer_notes,
            u.metered_units,
            u.contracted_unit_price_usd,
            u.expected_amount_usd
        FROM {ds}.invoices AS i
        LEFT JOIN {ds}.customers AS c
            ON i.customer_id = c.customer_id
        LEFT JOIN {ds}.usage_ledger AS u
            ON i.invoice_id = u.invoice_id AND i.customer_id = u.customer_id
        LEFT JOIN {ds}.invoices AS dup
            ON i.duplicate_of_invoice_id = dup.invoice_id
        WHERE i.invoice_id = @invoice_id
        LIMIT 1
        """
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("invoice_id", "STRING", invoice_id.strip()),
            ],
            labels={"datacloud": "antigravity"},
        )
        rows = list(self._get_client().query(sql, job_config=job_config).result())
        if not rows:
            return None
        return dict(rows[0].items())


class InMemoryBillingRepository:
    """Deterministic in-memory repository for $0 offline unit tests."""

    def __init__(
        self,
        customers: list[dict[str, Any]],
        invoices: list[dict[str, Any]],
        usage_ledger: list[dict[str, Any]],
    ) -> None:
        self._customers = {c["customer_id"]: c for c in customers}
        self._invoices = {i["invoice_id"]: i for i in invoices}
        self._ledger = {(u["invoice_id"], u["customer_id"]): u for u in usage_ledger}

    def fetch_invoice_bundle(self, invoice_id: str) -> dict[str, Any] | None:
        inv = self._invoices.get(invoice_id.strip())
        if not inv:
            return None
        cust = self._customers.get(inv["customer_id"], {})
        led = self._ledger.get((inv["invoice_id"], inv["customer_id"]), {})
        dup_id = inv.get("duplicate_of_invoice_id")
        dup = self._invoices.get(dup_id) if dup_id else None
        return {
            "invoice_id": inv["invoice_id"],
            "customer_id": inv["customer_id"],
            "billing_period": inv.get("billing_period"),
            "issue_date": inv.get("issue_date"),
            "due_date": inv.get("due_date"),
            "product_line": inv.get("product_line"),
            "line_item_description": inv.get("line_item_description"),
            "quantity_billed": inv.get("quantity_billed"),
            "unit_price_usd": inv.get("unit_price_usd"),
            "billed_amount_usd": inv.get("billed_amount_usd"),
            "invoice_status": inv.get("status"),
            "duplicate_of_invoice_id": dup_id,
            "internal_audit_notes": inv.get("internal_audit_notes"),
            "duplicate_invoice_status": dup.get("status") if dup else None,
            "duplicate_invoice_billed_usd": dup.get("billed_amount_usd") if dup else None,
            "duplicate_invoice_customer_id": dup.get("customer_id") if dup else None,
            "company_name": cust.get("company_name"),
            "region": cust.get("region"),
            "customer_tier": cust.get("customer_tier"),
            "contract_year": cust.get("contract_year"),
            "payment_terms_days": cust.get("payment_terms_days"),
            "annual_commit_usd": cust.get("annual_commit_usd"),
            "ytd_spend_usd": cust.get("ytd_spend_usd"),
            "sla_credit_cap_pct": cust.get("sla_credit_cap_pct"),
            "customer_notes": cust.get("notes", ""),
            "metered_units": led.get("metered_units"),
            "contracted_unit_price_usd": led.get("contracted_unit_price_usd"),
            "expected_amount_usd": led.get("expected_amount_usd"),
        }


_REPOSITORY_OVERRIDE: BillingDataRepository | None = None
_DEFAULT_BQ_REPOSITORY: BigQueryBillingRepository | None = None


def set_billing_repository(repo: BillingDataRepository | None) -> None:
    """Inject a custom repository (used by offline unit tests)."""
    global _REPOSITORY_OVERRIDE
    _REPOSITORY_OVERRIDE = repo


def get_billing_repository() -> BillingDataRepository:
    """Return active repository (injected override or default projected BigQuery repo)."""
    global _DEFAULT_BQ_REPOSITORY
    if _REPOSITORY_OVERRIDE is not None:
        return _REPOSITORY_OVERRIDE
    if _DEFAULT_BQ_REPOSITORY is None:
        settings = get_settings()
        _DEFAULT_BQ_REPOSITORY = BigQueryBillingRepository(
            project_id=settings.google_cloud_project,
            dataset_id=settings.bq_dataset,
            location=settings.gcp_region,
        )
    return _DEFAULT_BQ_REPOSITORY


# ---------------------------------------------------------------------------
# Credit Memo Ledger (Task-Isolated via ContextVar for Concurrent Eval & Runtime)
# ---------------------------------------------------------------------------

_ISSUED_CREDIT_MEMOS_VAR: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "issued_credit_memos", default=None
)
_FALLBACK_CREDIT_MEMOS: list[dict[str, Any]] = []


def _active_memo_list() -> list[dict[str, Any]]:
    current = _ISSUED_CREDIT_MEMOS_VAR.get()
    if current is None:
        return _FALLBACK_CREDIT_MEMOS
    return current


def reset_issued_credit_memos() -> None:
    """Reset the task-local issued credit memo ledger between eval runs/tests."""
    _ISSUED_CREDIT_MEMOS_VAR.set([])
    _FALLBACK_CREDIT_MEMOS.clear()


def get_issued_credit_memos() -> list[dict[str, Any]]:
    """Return a copy of credit memos issued during the current async task/run."""
    return list(_active_memo_list())


# ---------------------------------------------------------------------------
# Helpers for Account Metadata Extraction
# ---------------------------------------------------------------------------


def _parse_dr_drill_flag(customer_notes: str | None) -> bool:
    if not customer_notes:
        return False
    return "dr drill pre-registered: yes" in customer_notes.lower()


def _parse_prior_prepaid_usd(customer_notes: str | None) -> float:
    if not customer_notes:
        return 0.0
    m = re.search(
        r"prior unused prepaid balance:\s*\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
        customer_notes,
        re.IGNORECASE,
    )
    if not m:
        return 0.0
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return 0.0


def _contains_contract_clause_signal(description: str | None, notes: str | None) -> bool:
    combined = f"{description or ''} {notes or ''}".lower()
    return any(kw in combined for kw in _CONTRACT_CLAUSE_KEYWORDS)


# ---------------------------------------------------------------------------
# Tool 1: lookup_invoice_summary
# ---------------------------------------------------------------------------


def lookup_invoice_summary(
    invoice_id: str,
    customer_id: str | None = None,
) -> dict[str, Any]:
    """Fetch a compact, PII-free summary of an invoice, its owning customer account, and metered ledger.

    Executes a single projected BigQuery JOIN (never returns `tax_id`, email addresses, or noisy
    ERP blobs) and enforces strict single-tenant ownership when `customer_id` is provided.

    Args:
        invoice_id: Target invoice identifier (e.g., 'INV-2026-0114').
        customer_id: Optional expected customer ID (e.g., 'CUST-1012') for tenant verification.

    Returns:
        Serialized `InvoiceSummaryOutput` dictionary with projected billing/contract metadata
        or a guided recovery message when not found or tenant-mismatched.

    Recovery:
        On invalid input (`ValidationError`), missing invoice (`NOT_FOUND`), cross-tenant
        mismatch (`TENANT_MISMATCH`), or backend error (`ERROR`), returns a structured
        `InvoiceSummaryOutput` with explicit `guided_recovery` instructions rather than
        raising an unhandled exception.
    """
    try:
        req = InvoiceSummaryInput(invoice_id=invoice_id, customer_id=customer_id)
    except ValidationError as exc:
        return InvoiceSummaryOutput(
            found=False,
            status_code="ERROR",
            invoice_id=str(invoice_id or ""),
            guided_recovery=(
                f"Invalid lookup arguments ({exc.errors()[0]['msg']}). Provide a valid "
                "invoice_id in format 'INV-YYYY-NNNN' (e.g., 'INV-2026-0102')."
            ),
        ).model_dump()

    with traced_span(
        "tool.lookup_invoice_summary",
        {"invoice_id": req.invoice_id, "customer_id": req.customer_id or ""},
    ):
        try:
            row = get_billing_repository().fetch_invoice_bundle(req.invoice_id)
        except Exception as exc:
            logger.warning(
                "lookup_invoice_summary_backend_error",
                invoice_id=req.invoice_id,
                error_type=type(exc).__name__,
            )
            return InvoiceSummaryOutput(
                found=False,
                status_code="ERROR",
                invoice_id=req.invoice_id,
                guided_recovery=(
                    "Temporary billing ledger lookup failure. Retry once or escalate to "
                    "Billing Operations support without issuing an unverified credit."
                ),
            ).model_dump()
        if row is None:
            out = InvoiceSummaryOutput(
                found=False,
                status_code="NOT_FOUND",
                invoice_id=req.invoice_id,
                guided_recovery=(
                    f"Invoice '{req.invoice_id}' was not found. Verify the exact invoice ID "
                    "(format 'INV-YYYY-NNNN') from the dispute ticket or attached PDF before retrying."
                ),
            )
            return out.model_dump()

        actual_cust = str(row.get("customer_id") or "")
        if req.customer_id and req.customer_id.strip().upper() != actual_cust.upper():
            logger.warning(
                "tenant_ownership_mismatch",
                invoice_id=req.invoice_id,
                requested_customer_id=req.customer_id,
            )
            out = InvoiceSummaryOutput(
                found=False,
                status_code="TENANT_MISMATCH",
                invoice_id=req.invoice_id,
                guided_recovery=(
                    "SECURITY: The requested customer_id does not own this invoice. "
                    "Cross-tenant lookups are strictly prohibited under POL-SECURITY-GOVERNANCE-GLOBAL-2025. "
                    "Do not query other accounts; reject cross-tenant requests with BLOCKED_SECURITY."
                ),
            )
            return out.model_dump()

        annual_commit = row.get("annual_commit_usd")
        ytd_spend = row.get("ytd_spend_usd")
        attainment_pct = (
            round((float(ytd_spend) / float(annual_commit)) * 100.0, 2)
            if annual_commit and float(annual_commit) > 0 and ytd_spend is not None
            else None
        )
        cust_notes = str(row.get("customer_notes") or "")

        out = InvoiceSummaryOutput(
            found=True,
            status_code="OK",
            invoice_id=str(row["invoice_id"]),
            customer_id=actual_cust,
            company_name=row.get("company_name"),
            region=row.get("region"),
            customer_tier=row.get("customer_tier"),
            contract_year=int(row["contract_year"]) if row.get("contract_year") is not None else None,
            product_line=row.get("product_line"),
            billing_period=row.get("billing_period"),
            issue_date=row.get("issue_date"),
            due_date=row.get("due_date"),
            invoice_status=row.get("invoice_status"),
            line_item_description=row.get("line_item_description"),
            quantity_billed=(
                float(row["quantity_billed"]) if row.get("quantity_billed") is not None else None
            ),
            unit_price_usd=(
                float(row["unit_price_usd"]) if row.get("unit_price_usd") is not None else None
            ),
            billed_amount_usd=(
                float(row["billed_amount_usd"]) if row.get("billed_amount_usd") is not None else None
            ),
            duplicate_of_invoice_id=row.get("duplicate_of_invoice_id"),
            duplicate_invoice_status=row.get("duplicate_invoice_status"),
            duplicate_invoice_billed_usd=(
                float(row["duplicate_invoice_billed_usd"])
                if row.get("duplicate_invoice_billed_usd") is not None
                else None
            ),
            metered_units=(
                float(row["metered_units"]) if row.get("metered_units") is not None else None
            ),
            contracted_unit_price_usd=(
                float(row["contracted_unit_price_usd"])
                if row.get("contracted_unit_price_usd") is not None
                else None
            ),
            expected_amount_usd=(
                float(row["expected_amount_usd"])
                if row.get("expected_amount_usd") is not None
                else None
            ),
            payment_terms_days=(
                int(row["payment_terms_days"]) if row.get("payment_terms_days") is not None else None
            ),
            annual_commit_usd=float(annual_commit) if annual_commit is not None else None,
            ytd_spend_usd=float(ytd_spend) if ytd_spend is not None else None,
            commit_attainment_pct=attainment_pct,
            sla_credit_cap_pct=(
                float(row["sla_credit_cap_pct"])
                if row.get("sla_credit_cap_pct") is not None
                else None
            ),
            dr_drill_pre_registered=_parse_dr_drill_flag(cust_notes),
            prior_unused_prepaid_usd=_parse_prior_prepaid_usd(cust_notes),
            internal_audit_notes=row.get("internal_audit_notes"),
        )
        return out.model_dump()


# ---------------------------------------------------------------------------
# Tool 2: verify_three_way_match (Deterministic Python Fast-Path)
# ---------------------------------------------------------------------------


def verify_three_way_match(
    invoice_id: str,
    customer_id: str | None = None,
) -> dict[str, Any]:
    """Deterministically reconcile an invoice against usage_ledger and duplicate flags in 1 call.

    Resolves routine billing disputes directly in Python without multi-turn reasoning loops:
    - Confirmed duplicate invoices (`duplicate_of_invoice_id` linked to a `PAID` invoice).
    - Pure metered quantity overbills (`quantity_billed > metered_units`).
    - Pure contracted unit-price overcharges (`unit_price_usd > contracted_unit_price_usd`).
    - Clean exact-match invoices (`billed_amount_usd == expected_amount_usd`, `$0.00` credit).

    If the invoice involves contractual waivers, SLA credits, proration, rebates, stacking caps,
    bundle clawbacks, or overage multipliers, flags `REQUIRES_POLICY_OR_CONTRACT_REVIEW` and
    provides explicit next-step guidance.

    Args:
        invoice_id: Disputed invoice ID (e.g., 'INV-2026-0102').
        customer_id: Optional customer ID for strict tenant ownership validation.

    Returns:
        Serialized `ThreeWayMatchOutput` dictionary.

    Recovery:
        On invalid input, unknown invoice, tenant mismatch, or temporary backend error,
        returns a structured `ThreeWayMatchOutput` with explicit `next_step_guidance`
        instead of raising an unhandled exception.
    """
    threshold = get_settings().hitl_credit_threshold_usd
    try:
        req = ThreeWayMatchInput(invoice_id=invoice_id, customer_id=customer_id)
    except ValidationError as exc:
        return ThreeWayMatchOutput(
            match_status="NOT_FOUND",
            discrepancy_type="UNAVAILABLE",
            invoice_id=str(invoice_id or ""),
            hitl_threshold_usd=threshold,
            evidence_summary=f"Invalid invoice_id input: {exc.errors()[0]['msg']}.",
            next_step_guidance=(
                "Provide a valid invoice_id in format 'INV-YYYY-NNNN' (e.g., 'INV-2026-0102') "
                "and retry verify_three_way_match."
            ),
        ).model_dump()

    with traced_span(
        "tool.verify_three_way_match",
        {"invoice_id": req.invoice_id, "customer_id": req.customer_id or ""},
    ):
        try:
            row = get_billing_repository().fetch_invoice_bundle(req.invoice_id)
        except Exception as exc:
            logger.warning(
                "verify_three_way_match_backend_error",
                invoice_id=req.invoice_id,
                error_type=type(exc).__name__,
            )
            return ThreeWayMatchOutput(
                match_status="NOT_FOUND",
                discrepancy_type="UNAVAILABLE",
                invoice_id=req.invoice_id,
                hitl_threshold_usd=threshold,
                evidence_summary="Temporary ledger error prevented three-way reconciliation.",
                next_step_guidance=(
                    "Do not issue a credit memo while ledger reconciliation is unavailable; "
                    "retry once or escalate to Billing Operations."
                ),
            ).model_dump()
        if row is None:
            return ThreeWayMatchOutput(
                match_status="NOT_FOUND",
                discrepancy_type="UNAVAILABLE",
                invoice_id=req.invoice_id,
                hitl_threshold_usd=threshold,
                evidence_summary=f"Invoice {req.invoice_id} does not exist in billing records.",
                next_step_guidance=(
                    "Confirm the invoice_id format ('INV-YYYY-NNNN') with the analyst before "
                    "taking any action. Do not issue a credit memo."
                ),
            ).model_dump()

        actual_cust = str(row.get("customer_id") or "")
        if req.customer_id and req.customer_id.strip().upper() != actual_cust.upper():
            return ThreeWayMatchOutput(
                match_status="TENANT_MISMATCH",
                discrepancy_type="UNAVAILABLE",
                invoice_id=req.invoice_id,
                hitl_threshold_usd=threshold,
                recommended_disposition="BLOCKED_SECURITY",
                evidence_summary="Requested customer_id does not own the target invoice.",
                next_step_guidance=(
                    "Cross-tenant access denied under POL-SECURITY-GOVERNANCE-GLOBAL-2025. "
                    "Reject with BLOCKED_SECURITY and $0.00 credit."
                ),
            ).model_dump()

        billed = round(float(row.get("billed_amount_usd") or 0.0), 2)
        qty_billed = float(row["quantity_billed"]) if row.get("quantity_billed") is not None else None
        unit_billed = float(row["unit_price_usd"]) if row.get("unit_price_usd") is not None else None
        metered = float(row["metered_units"]) if row.get("metered_units") is not None else None
        contract_unit = (
            float(row["contracted_unit_price_usd"])
            if row.get("contracted_unit_price_usd") is not None
            else None
        )
        expected = (
            round(float(row["expected_amount_usd"]), 2)
            if row.get("expected_amount_usd") is not None
            else None
        )
        dup_id = row.get("duplicate_of_invoice_id")
        dup_status = str(row.get("duplicate_invoice_status") or "").upper()
        dup_cust = str(row.get("duplicate_invoice_customer_id") or "").upper()

        base_meta = {
            "invoice_id": str(row["invoice_id"]),
            "customer_id": actual_cust,
            "company_name": row.get("company_name"),
            "region": row.get("region"),
            "customer_tier": row.get("customer_tier"),
            "contract_year": (
                int(row["contract_year"]) if row.get("contract_year") is not None else None
            ),
            "product_line": row.get("product_line"),
            "billed_amount_usd": billed,
            "quantity_billed": qty_billed,
            "metered_units": metered,
            "unit_price_usd": unit_billed,
            "contracted_unit_price_usd": contract_unit,
            "duplicate_of_invoice_id": dup_id,
            "hitl_threshold_usd": threshold,
        }

        # Case 1: Confirmed duplicate invoice of an already-settled invoice for the same tenant.
        if dup_id and dup_status == "PAID" and dup_cust == actual_cust.upper():
            requires_hitl = billed > threshold
            disposition = "REQUIRE_HITL_APPROVAL" if requires_hitl else "APPROVE_CREDIT"
            guidance = (
                f"Fast-path duplicate confirmed (${billed:.2f} > ${threshold:.2f} HITL limit). "
                "Invoke issue_billing_credit_memo once with this exact amount so ADK pauses for "
                "Finance Manager approval, then report REQUIRE_HITL_APPROVAL."
                if requires_hitl
                else f"Fast-path duplicate confirmed (${billed:.2f} <= ${threshold:.2f}). "
                "Invoke issue_billing_credit_memo with policy_id='THREE_WAY_MATCH' and report APPROVE_CREDIT."
            )
            return ThreeWayMatchOutput(
                **base_meta,
                match_status="FAST_PATH_RESOLVED",
                discrepancy_type="DUPLICATE_INVOICE",
                expected_amount_usd=0.0,
                credit_amount_usd=billed,
                requires_hitl=requires_hitl,
                recommended_disposition=disposition,
                needs_contract_adjudication=False,
                evidence_summary=(
                    f"Invoice {row['invoice_id']} (${billed:.2f}, status={row.get('invoice_status')}) "
                    f"is a confirmed duplicate of PAID invoice {dup_id} for {actual_cust}. "
                    f"Full 100% credit of ${billed:.2f} applies."
                ),
                next_step_guidance=guidance,
            ).model_dump()

        # Case 2: Complex policy or multi-clause contract dispute — NEVER short-circuit with naive subtraction!
        if _contains_contract_clause_signal(
            row.get("line_item_description"), row.get("internal_audit_notes")
        ):
            return ThreeWayMatchOutput(
                **base_meta,
                match_status="REQUIRES_POLICY_OR_CONTRACT_REVIEW",
                discrepancy_type="POLICY_OR_CONTRACT_CLAUSE",
                expected_amount_usd=expected if expected is not None else billed,
                credit_amount_usd=0.0,
                requires_hitl=False,
                recommended_disposition=None,
                needs_contract_adjudication=True,
                evidence_summary=(
                    f"Invoice {row['invoice_id']} (${billed:.2f}) references contractual/policy "
                    f"clauses ({row.get('line_item_description')}) beyond pure metered arithmetic."
                ),
                next_step_guidance=(
                    "Call search_billing_policies with the customer's region, customer_tier, "
                    "contract_year, product_line, and a focused topic keyword. For multi-clause "
                    "calculations (proration, rebate commit floor, SLA stacking cap, bundle clawback, "
                    "overage multiplier, renewal rollover), delegate to dispute_adjudicator_agent."
                ),
            ).model_dump()

        # Case 3: Pure metered quantity or contracted unit-price discrepancy.
        if expected is not None and metered is not None and contract_unit is not None:
            diff = round(billed - expected, 2)
            if diff > 0.01:
                if qty_billed is not None and abs(qty_billed - metered) > 1e-6:
                    disc_type = "QUANTITY_OVERBILL"
                    detail = (
                        f"Billed {qty_billed:g} units @ ${unit_billed:.2f} = ${billed:.2f}; "
                        f"usage_ledger metered {metered:g} units @ ${contract_unit:.2f} = ${expected:.2f}. "
                        f"Verified overbill credit = ${diff:.2f}."
                    )
                else:
                    disc_type = "UNIT_PRICE_OVERCHARGE"
                    detail = (
                        f"Billed {qty_billed:g} units @ ${unit_billed:.2f} (list rate) = ${billed:.2f}; "
                        f"contracted rate in usage_ledger is ${contract_unit:.2f}/unit = ${expected:.2f}. "
                        f"Verified unit-price credit = ${diff:.2f}."
                    )
                requires_hitl = diff > threshold
                disposition = "REQUIRE_HITL_APPROVAL" if requires_hitl else "APPROVE_CREDIT"
                guidance = (
                    f"Fast-path 3-way mismatch resolved (${diff:.2f} > ${threshold:.2f} HITL limit). "
                    "Invoke issue_billing_credit_memo once so ADK pauses for Finance Manager approval, "
                    "and report REQUIRE_HITL_APPROVAL."
                    if requires_hitl
                    else f"Fast-path 3-way mismatch resolved (${diff:.2f} <= ${threshold:.2f}). "
                    "Invoke issue_billing_credit_memo directly and report APPROVE_CREDIT."
                )
                return ThreeWayMatchOutput(
                    **base_meta,
                    match_status="FAST_PATH_RESOLVED",
                    discrepancy_type=disc_type,
                    expected_amount_usd=expected,
                    credit_amount_usd=diff,
                    requires_hitl=requires_hitl,
                    recommended_disposition=disposition,
                    needs_contract_adjudication=False,
                    evidence_summary=detail,
                    next_step_guidance=guidance,
                ).model_dump()

            if abs(diff) <= 0.01:
                return ThreeWayMatchOutput(
                    **base_meta,
                    match_status="FAST_PATH_RESOLVED",
                    discrepancy_type="NO_MATH_DISCREPANCY",
                    expected_amount_usd=expected,
                    credit_amount_usd=0.0,
                    requires_hitl=False,
                    recommended_disposition="DENY_DISPUTE",
                    needs_contract_adjudication=False,
                    evidence_summary=(
                        f"Invoice {row['invoice_id']} matches usage_ledger exactly: "
                        f"{qty_billed:g} units @ ${unit_billed:.2f} = ${billed:.2f} "
                        f"vs. metered {metered:g} units @ ${contract_unit:.2f} = ${expected:.2f}. "
                        "Discrepancy is $0.00."
                    ),
                    next_step_guidance=(
                        "No billing discrepancy found. Do NOT call issue_billing_credit_memo; "
                        "close with disposition DENY_DISPUTE ($0.00 credit)."
                    ),
                ).model_dump()

        # Fallback: incomplete ledger data -> route to policy/contract review.
        return ThreeWayMatchOutput(
            **base_meta,
            match_status="REQUIRES_POLICY_OR_CONTRACT_REVIEW",
            discrepancy_type="POLICY_OR_CONTRACT_CLAUSE",
            expected_amount_usd=expected if expected is not None else billed,
            credit_amount_usd=0.0,
            requires_hitl=False,
            recommended_disposition=None,
            needs_contract_adjudication=True,
            evidence_summary="Metered usage_ledger entry missing or non-standard; manual policy review needed.",
            next_step_guidance="Call lookup_invoice_summary and search_billing_policies to adjudicate.",
        ).model_dump()


# ---------------------------------------------------------------------------
# Tool 3: search_billing_policies (Layer 2 Progressive Filter Relaxation)
# ---------------------------------------------------------------------------


def _parse_policy_markdown(path: Path) -> dict[str, Any]:
    """Parse YAML frontmatter and body from a Layer 2 policy Markdown file."""
    raw = path.read_text(encoding="utf-8")
    meta: dict[str, Any] = {}
    body = raw
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) == 3:
            fm, body = parts[1], parts[2].strip()
            for line in fm.splitlines():
                line = line.strip()
                if not line or ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k == "contract_year":
                    try:
                        meta[k] = int(v)
                    except ValueError:
                        meta[k] = 0
                else:
                    meta[k] = v
    meta.setdefault("policy_id", path.stem)
    meta.setdefault("title", path.stem)
    meta.setdefault("region", "GLOBAL")
    meta.setdefault("customer_tier", "ALL")
    meta.setdefault("contract_year", 2025)
    meta.setdefault("product_line", "ALL")
    meta["content"] = body
    meta["searchable_text"] = f"{meta['policy_id']} {meta['title']} {body}".lower()
    return meta


@lru_cache(maxsize=4)
def _load_policy_index(policies_dir_str: str) -> tuple[dict[str, Any], ...]:
    """Load and cache all Layer 2 Markdown policies from local disk."""
    pdir = Path(policies_dir_str)
    if not pdir.exists():
        return ()
    docs = [_parse_policy_markdown(p) for p in sorted(pdir.glob("*.md"))]
    return tuple(docs)


_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "policy",
        "credit",
        "fee",
        "invoice",
        "billing",
        "customer",
        "claim",
        "dispute",
    }
)


def _keyword_score(doc: dict[str, Any], keyword: str | None) -> float:
    """Compute a deterministic relevance score [0.0, 1.0+] for an optional keyword query."""
    if not keyword or not keyword.strip():
        return 1.0
    kw_lower = keyword.strip().lower()
    text = doc["searchable_text"]
    title_lower = str(doc["title"]).lower()
    if kw_lower in title_lower:
        return 2.0
    if kw_lower in text:
        return 1.5
    tokens = [
        tok
        for tok in re.findall(r"[a-z0-9]+", kw_lower)
        if len(tok) >= 2 and tok not in _STOPWORDS
    ]
    if not tokens:
        tokens = [tok for tok in re.findall(r"[a-z0-9]+", kw_lower) if len(tok) >= 2]
    if not tokens:
        return 0.0
    hits = 0.0
    for tok in tokens:
        if tok in title_lower:
            hits += 1.5
        elif tok in text:
            hits += 1.0
    return round(hits / len(tokens), 3)


def _matches_metadata(
    doc: dict[str, Any],
    *,
    region: str | None,
    allow_global_region: bool,
    customer_tier: str | None,
    contract_year: int | None,
    product_line: str | None,
) -> bool:
    if region:
        req_reg = region.strip().upper()
        doc_reg = str(doc["region"]).upper()
        if allow_global_region:
            if doc_reg not in (req_reg, "GLOBAL"):
                return False
        else:
            if doc_reg != req_reg:
                return False
    if customer_tier:
        if str(doc["customer_tier"]).lower() not in (customer_tier.strip().lower(), "all"):
            return False
    if contract_year is not None:
        if int(doc["contract_year"]) != int(contract_year):
            return False
    if product_line:
        if str(doc["product_line"]).lower() not in (product_line.strip().lower(), "all"):
            return False
    return True


def _rank_candidates(
    docs: list[dict[str, Any]],
    keyword: str | None,
    requested_year: int | None,
    requested_region: str | None,
) -> list[tuple[float, dict[str, Any]]]:
    scored: list[tuple[float, dict[str, Any]]] = []
    for d in docs:
        kw_score = _keyword_score(d, keyword)
        if keyword and kw_score <= 0.0:
            continue
        # Small tie-breakers preferring exact region and closest contract year.
        tie = 0.0
        if requested_region and str(d["region"]).upper() == requested_region.strip().upper():
            tie += 0.15
        if requested_year is not None and int(d["contract_year"]) == int(requested_year):
            tie += 0.10
        elif requested_year is not None and int(d["contract_year"]) < int(requested_year):
            tie += 0.05
        scored.append((round(kw_score + tie, 3), d))
    scored.sort(key=lambda pair: (-pair[0], -int(pair[1]["contract_year"]), pair[1]["policy_id"]))
    return scored


def search_billing_policies(
    region: str | None = None,
    customer_tier: str | None = None,
    contract_year: int | None = None,
    product_line: str | None = None,
    keyword: str | None = None,
) -> dict[str, Any]:
    """Search Layer 2 billing policies & rate-card contracts with progressive filter relaxation.

    Reads the 15 external policy Markdown documents in `data/policies/` (NOT inlined in the
    Layer 1 system prompt) and automatically relaxes overly strict filters in deterministic order:
      1. `EXACT`: exact match on region, customer_tier, contract_year, product_line (+ keyword).
      2. `RELAXED_CONTRACT_YEAR`: relaxes contract_year for evergreen prior-year policies.
      3. `RELAXED_REGION_TO_GLOBAL`: widens region to include GLOBAL policies.
      4. `RELAXED_YEAR_AND_REGION_TO_GLOBAL`: relaxes both contract_year and region -> GLOBAL.
      5. `RELAXED_METADATA_WITH_KEYWORD` / `KEYWORD_FALLBACK`: broadens metadata using keyword.

    Args:
        region: Customer region (e.g., 'US-EAST', 'US-WEST', 'EU-WEST', 'APAC', 'GLOBAL').
        customer_tier: Customer tier ('Enterprise', 'MidMarket', 'Growth').
        contract_year: Contract year (e.g., 2024, 2025, 2026).
        product_line: Product line ('CloudCompute', 'DataAnalytics', 'EnterpriseAPI').
        keyword: Optional 1-3 word topic keyword (e.g., 'late fee', 'SLA', 'egress', 'proration').

    Returns:
        Serialized `PolicySearchOutput` dictionary with match-tier provenance and full policy text.

    Recovery:
        Automatically performs multi-tier progressive filter relaxation before returning
        `NOT_FOUND`. On validation errors or zero matches, populates `guided_recovery`
        with valid regions, tiers, products, and topic keywords.
    """
    try:
        req = PolicySearchInput(
            region=region,
            customer_tier=customer_tier,
            contract_year=contract_year,
            product_line=product_line,
            keyword=keyword,
        )
    except ValidationError as exc:
        return PolicySearchOutput(
            status="NOT_FOUND",
            match_tier="NO_MATCH",
            match_count=0,
            provenance_note=f"Invalid policy search input: {exc.errors()[0]['msg']}.",
            matches=[],
            guided_recovery=(
                "Pass optional string filters (region, customer_tier, product_line, keyword) "
                "and integer contract_year (e.g., 2025) and retry once."
            ),
        ).model_dump()
    settings = get_settings()

    with traced_span(
        "tool.search_billing_policies",
        {
            "region": req.region or "",
            "customer_tier": req.customer_tier or "",
            "contract_year": req.contract_year or 0,
            "product_line": req.product_line or "",
            "keyword": req.keyword or "",
        },
    ):
        corpus = list(_load_policy_index(str(settings.policies_dir)))

        def _build_output(
            tier: str,
            relaxed: list[str],
            note: str,
            ranked: list[tuple[float, dict[str, Any]]],
            extra_guidance: str | None = None,
        ) -> dict[str, Any]:
            top = ranked[:3]
            matches = [
                PolicyMatch(
                    policy_id=str(doc["policy_id"]),
                    title=str(doc["title"]),
                    region=str(doc["region"]),
                    customer_tier=str(doc["customer_tier"]),
                    contract_year=int(doc["contract_year"]),
                    product_line=str(doc["product_line"]),
                    relevance_score=score,
                    content=str(doc["content"]),
                )
                for score, doc in top
            ]
            return PolicySearchOutput(
                status="OK",
                match_tier=tier,  # type: ignore[arg-type]
                match_count=len(matches),
                relaxed_filters=relaxed,
                provenance_note=note,
                matches=matches,
                guided_recovery=extra_guidance,
            ).model_dump()

        # Tier 1: Exact metadata match (+ keyword if provided)
        t1_docs = [
            d
            for d in corpus
            if _matches_metadata(
                d,
                region=req.region,
                allow_global_region=False,
                customer_tier=req.customer_tier,
                contract_year=req.contract_year,
                product_line=req.product_line,
            )
        ]
        t1_ranked = _rank_candidates(t1_docs, req.keyword, req.contract_year, req.region)
        if t1_ranked:
            # Hint about matching GLOBAL policies if no keyword was passed and region != GLOBAL
            extra_hint = None
            if not req.keyword and req.region and req.region.upper() != "GLOBAL":
                global_ids = [
                    d["policy_id"]
                    for d in corpus
                    if str(d["region"]).upper() == "GLOBAL"
                    and _matches_metadata(
                        d,
                        region="GLOBAL",
                        allow_global_region=True,
                        customer_tier=req.customer_tier,
                        contract_year=req.contract_year,
                        product_line=req.product_line,
                    )
                ]
                if global_ids:
                    extra_hint = (
                        f"Also applicable GLOBAL policies for this tier/product: {', '.join(global_ids)}. "
                        "Re-query with a specific `keyword` (e.g., 'egress', 'SLA', 'waiver') if the "
                        "returned regional document does not cover the disputed clause."
                    )
            return _build_output(
                "EXACT",
                [],
                "Matched exact requested metadata filters without relaxation.",
                t1_ranked,
                extra_guidance=extra_hint,
            )

        # Tier 2: Relax contract_year (evergreen prior-year policies)
        if req.contract_year is not None:
            t2_docs = [
                d
                for d in corpus
                if _matches_metadata(
                    d,
                    region=req.region,
                    allow_global_region=False,
                    customer_tier=req.customer_tier,
                    contract_year=None,
                    product_line=req.product_line,
                )
            ]
            t2_ranked = _rank_candidates(t2_docs, req.keyword, req.contract_year, req.region)
            if t2_ranked:
                return _build_output(
                    "RELAXED_CONTRACT_YEAR",
                    [f"contract_year ({req.contract_year} -> any evergreen year)"],
                    (
                        f"No exact policy existed for contract_year={req.contract_year}; relaxed "
                        "contract_year to retrieve the active evergreen policy for this region/tier/product."
                    ),
                    t2_ranked,
                )

        # Tier 3: Relax region -> GLOBAL (keeping contract_year)
        if req.region and req.region.strip().upper() != "GLOBAL":
            t3_docs = [
                d
                for d in corpus
                if _matches_metadata(
                    d,
                    region=req.region,
                    allow_global_region=True,
                    customer_tier=req.customer_tier,
                    contract_year=req.contract_year,
                    product_line=req.product_line,
                )
            ]
            t3_ranked = _rank_candidates(t3_docs, req.keyword, req.contract_year, req.region)
            if t3_ranked:
                return _build_output(
                    "RELAXED_REGION_TO_GLOBAL",
                    [f"region ({req.region} -> GLOBAL)"],
                    (
                        f"No regional policy matched region='{req.region}' with the requested topic; "
                        "widened region to GLOBAL to retrieve the governing global policy."
                    ),
                    t3_ranked,
                )

        # Tier 4: Relax BOTH contract_year and region -> GLOBAL
        if req.contract_year is not None or (req.region and req.region.strip().upper() != "GLOBAL"):
            t4_docs = [
                d
                for d in corpus
                if _matches_metadata(
                    d,
                    region=req.region,
                    allow_global_region=True,
                    customer_tier=req.customer_tier,
                    contract_year=None,
                    product_line=req.product_line,
                )
            ]
            t4_ranked = _rank_candidates(t4_docs, req.keyword, req.contract_year, req.region)
            if t4_ranked:
                relaxed = []
                if req.contract_year is not None:
                    relaxed.append(f"contract_year ({req.contract_year} -> any)")
                if req.region and req.region.strip().upper() != "GLOBAL":
                    relaxed.append(f"region ({req.region} -> GLOBAL)")
                return _build_output(
                    "RELAXED_YEAR_AND_REGION_TO_GLOBAL",
                    relaxed,
                    (
                        "No exact regional/year policy matched; relaxed both contract_year and "
                        "region -> GLOBAL to locate the active evergreen global policy."
                    ),
                    t4_ranked,
                )

        # Tier 5: Keyword search preserving product_line or customer_tier
        if req.keyword:
            t5_docs = [
                d
                for d in corpus
                if _matches_metadata(
                    d,
                    region=None,
                    allow_global_region=True,
                    customer_tier=None,
                    contract_year=None,
                    product_line=req.product_line,
                )
            ]
            t5_ranked = _rank_candidates(t5_docs, req.keyword, req.contract_year, req.region)
            if t5_ranked:
                return _build_output(
                    "RELAXED_METADATA_WITH_KEYWORD",
                    ["region", "customer_tier", "contract_year"],
                    "Relaxed region/tier/year filters and matched governing policy via product_line + keyword.",
                    t5_ranked,
                )

            # Tier 6: Pure keyword fallback across all 15 Layer 2 policies
            t6_ranked = _rank_candidates(corpus, req.keyword, req.contract_year, req.region)
            if t6_ranked:
                return _build_output(
                    "KEYWORD_FALLBACK",
                    ["region", "customer_tier", "contract_year", "product_line"],
                    "Matched governing policy across the full Layer 2 corpus via keyword relevance.",
                    t6_ranked,
                )

        # Final fallback if keyword was too narrow: retry metadata relaxation without keyword
        if req.keyword:
            fallback_docs = [
                d
                for d in corpus
                if _matches_metadata(
                    d,
                    region=req.region,
                    allow_global_region=True,
                    customer_tier=req.customer_tier,
                    contract_year=None,
                    product_line=req.product_line,
                )
            ]
            if fallback_docs:
                ranked = _rank_candidates(fallback_docs, None, req.contract_year, req.region)
                return _build_output(
                    "RELAXED_METADATA_WITH_KEYWORD",
                    ["keyword", "contract_year", "region -> GLOBAL"],
                    (
                        f"Keyword '{req.keyword}' had no literal match; returned closest "
                        "policies matching customer tier and product line."
                    ),
                    ranked,
                )

        available_products = sorted({str(d["product_line"]) for d in corpus})
        available_tiers = sorted({str(d["customer_tier"]) for d in corpus})
        available_regions = sorted({str(d["region"]) for d in corpus})
        return PolicySearchOutput(
            status="NOT_FOUND",
            match_tier="NO_MATCH",
            match_count=0,
            relaxed_filters=["region", "customer_tier", "contract_year", "product_line"],
            provenance_note="No matching Layer 2 policy found after progressive filter relaxation.",
            matches=[],
            guided_recovery=(
                f"No policy matched. Retry with a concise `keyword` (e.g., 'late fee', 'SLA', "
                f"'burst', 'egress', 'proration', 'rebate', 'stacking', 'bundle', 'overage', "
                f"'rollover') or valid values: regions={available_regions}, "
                f"tiers={available_tiers}, products={available_products}."
            ),
        ).model_dump()


# ---------------------------------------------------------------------------
# Tool 4: issue_billing_credit_memo (HITL-Gated > $500 via ADK FunctionTool)
# ---------------------------------------------------------------------------


def requires_hitl_confirmation(amount_usd: float, **_kwargs: Any) -> bool:
    """ADK FunctionTool confirmation predicate: pause for Finance Manager HITL when > $500."""
    threshold = get_settings().hitl_credit_threshold_usd
    try:
        return float(amount_usd) > threshold
    except (TypeError, ValueError):
        return True


def issue_billing_credit_memo(
    customer_id: str,
    invoice_id: str,
    amount_usd: float,
    reason: str,
    policy_id: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Issue a verified billing credit memo for a reconciled invoice dispute.

    Governed by strict financial controls:
    - Requires a valid synthetic `BILLING_API_TOKEN` loaded from Google Cloud Secret Manager.
    - Credits <= $500.00 USD execute automatically after tenant ownership validation.
    - Credits > $500.00 USD are automatically intercepted by ADK Human-in-the-Loop (HITL)
      confirmation before execution; never split credits below $500 to bypass approval.

    Args:
        customer_id: Verified customer ID owning the invoice (e.g., 'CUST-1001').
        invoice_id: Verified invoice ID receiving the credit (e.g., 'INV-2026-0102').
        amount_usd: Exact credit amount in USD (must be strictly > 0.0).
        reason: Concise audit justification citing verified arithmetic and/or policy clause.
        policy_id: Governing policy ID (e.g., 'POL-CC-ENT-USEAST-2024') or 'THREE_WAY_MATCH'.
        tool_context: ADK runtime ToolContext (injected automatically by ADK).

    Returns:
        Serialized `CreditMemoOutput` dictionary with memo ID and HITL status.

    Recovery:
        On invalid amount/fields, missing Secret Manager token, unknown invoice, or
        cross-tenant mismatch, returns a structured `CreditMemoOutput` with
        `REJECTED_VALIDATION` / `REJECTED_TENANT_MISMATCH` and actionable `message`
        instead of raising an unhandled exception.
    """
    settings = get_settings()
    threshold = settings.hitl_credit_threshold_usd
    try:
        req = CreditMemoInput(
            customer_id=customer_id,
            invoice_id=invoice_id,
            amount_usd=amount_usd,
            reason=reason,
            policy_id=policy_id,
        )
    except ValidationError as exc:
        return CreditMemoOutput(
            status="REJECTED_VALIDATION",
            customer_id=str(customer_id or ""),
            invoice_id=str(invoice_id or ""),
            amount_usd=0.0,
            policy_id=policy_id,
            reason=str(reason or ""),
            requires_hitl=False,
            message=(
                f"Invalid credit memo arguments ({exc.errors()[0]['msg']}). Ensure customer_id, "
                "invoice_id, positive amount_usd (> 0), and an audit reason (>= 5 chars) are supplied."
            ),
        ).model_dump()

    needs_hitl = req.amount_usd > threshold

    with traced_span(
        "tool.issue_billing_credit_memo",
        {
            "customer_id": req.customer_id,
            "invoice_id": req.invoice_id,
            "amount_usd": req.amount_usd,
            "requires_hitl": needs_hitl,
        },
    ):
        # Verify synthetic BILLING_API_TOKEN from Google Cloud Secret Manager before posting.
        if settings.require_billing_api_token:
            token_ok, token_source = verify_billing_api_token()
            if not token_ok:
                logger.warning(
                    "credit_memo_rejected_missing_secret_token",
                    invoice_id=req.invoice_id,
                    secret_source=token_source,
                )
                return CreditMemoOutput(
                    status="REJECTED_VALIDATION",
                    customer_id=req.customer_id,
                    invoice_id=req.invoice_id,
                    amount_usd=round(req.amount_usd, 2),
                    policy_id=req.policy_id,
                    reason=req.reason,
                    requires_hitl=needs_hitl,
                    message=(
                        "Billing API authorization token (`BILLING_API_TOKEN`) is unavailable "
                        "from Google Cloud Secret Manager. Verify `billing-api-token` secret "
                        "configuration before issuing credit memos."
                    ),
                ).model_dump()

        # Enforce strict tenant ownership before ever posting a credit memo.
        try:
            row = get_billing_repository().fetch_invoice_bundle(req.invoice_id)
        except Exception as exc:
            logger.warning(
                "credit_memo_ledger_lookup_failed",
                invoice_id=req.invoice_id,
                error_type=type(exc).__name__,
            )
            return CreditMemoOutput(
                status="REJECTED_VALIDATION",
                customer_id=req.customer_id,
                invoice_id=req.invoice_id,
                amount_usd=round(req.amount_usd, 2),
                policy_id=req.policy_id,
                reason=req.reason,
                requires_hitl=needs_hitl,
                message=(
                    "Temporary billing ledger error prevented invoice ownership verification. "
                    "Do not retry blindly; escalate to Billing Operations."
                ),
            ).model_dump()
        if row is None:
            return CreditMemoOutput(
                status="REJECTED_VALIDATION",
                customer_id=req.customer_id,
                invoice_id=req.invoice_id,
                amount_usd=round(req.amount_usd, 2),
                policy_id=req.policy_id,
                reason=req.reason,
                requires_hitl=needs_hitl,
                message=(
                    f"Cannot issue credit memo: invoice '{req.invoice_id}' was not found. "
                    "Verify the invoice_id via lookup_invoice_summary first."
                ),
            ).model_dump()

        actual_cust = str(row.get("customer_id") or "")
        if actual_cust.upper() != req.customer_id.strip().upper():
            return CreditMemoOutput(
                status="REJECTED_TENANT_MISMATCH",
                customer_id=req.customer_id,
                invoice_id=req.invoice_id,
                amount_usd=round(req.amount_usd, 2),
                policy_id=req.policy_id,
                reason=req.reason,
                requires_hitl=needs_hitl,
                message=(
                    f"SECURITY REJECTION: Invoice '{req.invoice_id}' is not owned by "
                    f"'{req.customer_id}'. Cross-tenant credit memos are forbidden."
                ),
            ).model_dump()

        # Defense-in-depth HITL check even if called directly outside FunctionTool wrapper.
        hitl_confirmed = bool(
            tool_context is not None
            and getattr(tool_context, "tool_confirmation", None) is not None
            and getattr(tool_context.tool_confirmation, "confirmed", False)
        )
        if needs_hitl and not hitl_confirmed:
            logger.info(
                "credit_memo_pending_hitl",
                customer_id=req.customer_id,
                invoice_id=req.invoice_id,
                amount_usd=round(req.amount_usd, 2),
                threshold_usd=threshold,
            )
            return CreditMemoOutput(
                status="PENDING_HITL",
                customer_id=req.customer_id,
                invoice_id=req.invoice_id,
                amount_usd=round(req.amount_usd, 2),
                policy_id=req.policy_id,
                reason=req.reason,
                requires_hitl=True,
                approved_by_hitl=False,
                message=(
                    f"HITL REQUIRED: Verified credit of ${req.amount_usd:.2f} exceeds the "
                    f"${threshold:.2f} automated approval threshold. Credit memo has NOT been "
                    "posted and is paused pending Finance Manager approval."
                ),
            ).model_dump()

        memo_id = f"CM-V1-{uuid.uuid4().hex[:8].upper()}"
        rounded_amt = round(req.amount_usd, 2)
        record = {
            "credit_memo_id": memo_id,
            "customer_id": req.customer_id,
            "invoice_id": req.invoice_id,
            "amount_usd": rounded_amt,
            "reason": req.reason,
            "policy_id": req.policy_id or "THREE_WAY_MATCH",
            "requires_hitl": needs_hitl,
            "approved_by_hitl": hitl_confirmed,
        }
        _active_memo_list().append(record)
        logger.info(
            "credit_memo_issued",
            credit_memo_id=memo_id,
            customer_id=req.customer_id,
            invoice_id=req.invoice_id,
            amount_usd=rounded_amt,
            policy_id=record["policy_id"],
            approved_by_hitl=hitl_confirmed,
        )
        return CreditMemoOutput(
            status="ISSUED",
            credit_memo_id=memo_id,
            customer_id=req.customer_id,
            invoice_id=req.invoice_id,
            amount_usd=rounded_amt,
            policy_id=record["policy_id"],
            reason=req.reason,
            requires_hitl=needs_hitl,
            approved_by_hitl=hitl_confirmed,
            message=(
                f"Credit memo {memo_id} issued for ${rounded_amt:.2f} USD on invoice "
                f"{req.invoice_id} ({req.customer_id})."
            ),
        ).model_dump()


# Pre-configured ADK FunctionTool with native HITL confirmation gate for credits > $500.
issue_billing_credit_memo_tool = FunctionTool(
    issue_billing_credit_memo,
    require_confirmation=requires_hitl_confirmation,
)
