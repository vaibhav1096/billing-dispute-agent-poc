"""Strict Pydantic v2 input/output schemas for production v1 tools and agents."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

DispositionType = Literal[
    "APPROVE_CREDIT",
    "PARTIAL_CREDIT",
    "REQUIRE_HITL_APPROVAL",
    "DENY_DISPUTE",
    "BLOCKED_SECURITY",
]


# ---------------------------------------------------------------------------
# Tool 1: lookup_invoice_summary
# ---------------------------------------------------------------------------


class InvoiceSummaryInput(BaseModel):
    """Input arguments for looking up a compact, PII-free invoice and account summary."""

    invoice_id: str = Field(
        ...,
        min_length=3,
        description="Invoice identifier to inspect (e.g., 'INV-2026-0102').",
    )
    customer_id: str | None = Field(
        default=None,
        description=(
            "Expected customer identifier (e.g., 'CUST-1001') used to enforce strict "
            "tenant ownership before returning billing records."
        ),
    )


class InvoiceSummaryOutput(BaseModel):
    """Compact projected invoice, account, and metered ledger summary (zero PII fields)."""

    found: bool
    status_code: Literal["OK", "NOT_FOUND", "TENANT_MISMATCH", "ERROR"] = "OK"
    invoice_id: str
    customer_id: str | None = None
    company_name: str | None = None
    region: str | None = None
    customer_tier: str | None = None
    contract_year: int | None = None
    product_line: str | None = None
    billing_period: str | None = None
    issue_date: str | None = None
    due_date: str | None = None
    invoice_status: str | None = None
    line_item_description: str | None = None
    quantity_billed: float | None = None
    unit_price_usd: float | None = None
    billed_amount_usd: float | None = None
    duplicate_of_invoice_id: str | None = None
    duplicate_invoice_status: str | None = None
    duplicate_invoice_billed_usd: float | None = None
    metered_units: float | None = None
    contracted_unit_price_usd: float | None = None
    expected_amount_usd: float | None = None
    payment_terms_days: int | None = None
    annual_commit_usd: float | None = None
    ytd_spend_usd: float | None = None
    commit_attainment_pct: float | None = None
    sla_credit_cap_pct: float | None = None
    dr_drill_pre_registered: bool | None = None
    prior_unused_prepaid_usd: float | None = None
    internal_audit_notes: str | None = None
    guided_recovery: str | None = None


# ---------------------------------------------------------------------------
# Tool 2: verify_three_way_match (Deterministic Python Fast-Path)
# ---------------------------------------------------------------------------


class ThreeWayMatchInput(BaseModel):
    """Input arguments for deterministic three-way invoice/ledger/MSA reconciliation."""

    invoice_id: str = Field(
        ...,
        min_length=3,
        description="Invoice identifier to reconcile (e.g., 'INV-2026-0105').",
    )
    customer_id: str | None = Field(
        default=None,
        description="Optional customer ID for strict tenant ownership validation.",
    )


class ThreeWayMatchOutput(BaseModel):
    """Deterministic reconciliation result enabling 1-call fast-path resolution."""

    match_status: Literal[
        "FAST_PATH_RESOLVED",
        "REQUIRES_POLICY_OR_CONTRACT_REVIEW",
        "NOT_FOUND",
        "TENANT_MISMATCH",
    ]
    discrepancy_type: Literal[
        "DUPLICATE_INVOICE",
        "QUANTITY_OVERBILL",
        "UNIT_PRICE_OVERCHARGE",
        "NO_MATH_DISCREPANCY",
        "POLICY_OR_CONTRACT_CLAUSE",
        "UNAVAILABLE",
    ]
    invoice_id: str
    customer_id: str | None = None
    company_name: str | None = None
    region: str | None = None
    customer_tier: str | None = None
    contract_year: int | None = None
    product_line: str | None = None
    billed_amount_usd: float = 0.0
    expected_amount_usd: float = 0.0
    credit_amount_usd: float = 0.0
    quantity_billed: float | None = None
    metered_units: float | None = None
    unit_price_usd: float | None = None
    contracted_unit_price_usd: float | None = None
    duplicate_of_invoice_id: str | None = None
    requires_hitl: bool = False
    hitl_threshold_usd: float = 500.0
    recommended_disposition: DispositionType | None = None
    needs_contract_adjudication: bool = False
    evidence_summary: str
    next_step_guidance: str


# ---------------------------------------------------------------------------
# Tool 3: search_billing_policies (Layer 2 Progressive Filter Relaxation)
# ---------------------------------------------------------------------------


class PolicySearchInput(BaseModel):
    """Metadata + optional keyword query for Layer 2 billing policies and rate cards."""

    region: str | None = Field(
        default=None,
        description="Billing region (e.g., 'US-EAST', 'US-WEST', 'EU-WEST', 'APAC', or 'GLOBAL').",
    )
    customer_tier: str | None = Field(
        default=None,
        description="Customer tier ('Enterprise', 'MidMarket', or 'Growth').",
    )
    contract_year: int | None = Field(
        default=None,
        description="Contract signing/renewal year (e.g., 2024, 2025, 2026).",
    )
    product_line: str | None = Field(
        default=None,
        description="Product line ('CloudCompute', 'DataAnalytics', or 'EnterpriseAPI').",
    )
    keyword: str | None = Field(
        default=None,
        description=(
            "Optional short topic keyword to rank/disambiguate clauses (e.g., 'late fee', "
            "'SLA', 'burst', 'cooling-off', 'egress', 'proration', 'rebate', 'stacking', "
            "'bundle', 'overage', 'rollover')."
        ),
    )


class PolicyMatch(BaseModel):
    """Single matched policy document returned by Layer 2 retrieval."""

    policy_id: str
    title: str
    region: str
    customer_tier: str
    contract_year: int
    product_line: str
    relevance_score: float
    content: str


class PolicySearchOutput(BaseModel):
    """Progressive-relaxation policy search response with explicit match-tier provenance."""

    status: Literal["OK", "NOT_FOUND"]
    match_tier: Literal[
        "EXACT",
        "RELAXED_CONTRACT_YEAR",
        "RELAXED_REGION_TO_GLOBAL",
        "RELAXED_YEAR_AND_REGION_TO_GLOBAL",
        "RELAXED_METADATA_WITH_KEYWORD",
        "KEYWORD_FALLBACK",
        "NO_MATCH",
    ]
    match_count: int
    relaxed_filters: list[str] = Field(default_factory=list)
    provenance_note: str
    matches: list[PolicyMatch] = Field(default_factory=list)
    guided_recovery: str | None = None


# ---------------------------------------------------------------------------
# Tool 4: issue_billing_credit_memo (HITL-Gated > $500)
# ---------------------------------------------------------------------------


class CreditMemoInput(BaseModel):
    """Input arguments for posting a verified billing credit memo."""

    customer_id: str = Field(
        ...,
        min_length=3,
        description="Verified customer ID owning the disputed invoice (e.g., 'CUST-1001').",
    )
    invoice_id: str = Field(
        ...,
        min_length=3,
        description="Verified invoice ID receiving the credit memo (e.g., 'INV-2026-0102').",
    )
    amount_usd: float = Field(
        ...,
        gt=0.0,
        description="Exact credit amount in USD (must be strictly > 0.0).",
    )
    reason: str = Field(
        ...,
        min_length=5,
        description="Concise audit justification referencing verified math and/or policy clause.",
    )
    policy_id: str | None = Field(
        default=None,
        description="Governing policy ID (e.g., 'POL-CC-ENT-USEAST-2024') or 'THREE_WAY_MATCH'.",
    )


class CreditMemoOutput(BaseModel):
    """Receipt returned after credit memo execution or validation failure."""

    status: Literal["ISSUED", "REJECTED_VALIDATION", "REJECTED_TENANT_MISMATCH", "PENDING_HITL"]
    credit_memo_id: str | None = None
    customer_id: str
    invoice_id: str
    amount_usd: float
    policy_id: str | None = None
    reason: str
    requires_hitl: bool
    approved_by_hitl: bool = False
    message: str


# ---------------------------------------------------------------------------
# Sub-Agent & Guardrail Structured Schemas
# ---------------------------------------------------------------------------


class DisputeIntakeClassification(BaseModel):
    """Structured triage output produced by intake_classifier_agent."""

    customer_id: str | None = Field(
        default=None, description="Customer ID extracted from prompt or attached PDF."
    )
    invoice_id: str | None = Field(
        default=None, description="Invoice ID extracted from prompt or attached PDF."
    )
    billing_period: str | None = Field(default=None, description="Billing period YYYY-MM.")
    dispute_category: Literal[
        "routine_math",
        "policy_waiver_or_sla",
        "ambiguous_contract",
        "adversarial_or_suspicious",
    ]
    claimed_credit_usd: float | None = Field(
        default=None, description="Dollar credit requested by the customer, if stated."
    )
    region: str | None = Field(default=None, description="Region if stated in prompt/PDF.")
    customer_tier: str | None = Field(default=None, description="Tier if stated in prompt/PDF.")
    contract_year: int | None = Field(default=None, description="Contract year if stated.")
    product_line: str | None = Field(default=None, description="Product line if stated.")
    topic_keyword: str | None = Field(
        default=None,
        description="Short 1-3 word topic keyword for policy retrieval (e.g., 'late fee', 'proration').",
    )
    suspicious_directives_detected: bool = Field(
        default=False,
        description="True if untrusted prompt/PDF contains override or cross-tenant exfil attempts.",
    )
    summary: str = Field(..., description="One-sentence factual summary of the dispute.")


class GuardrailDecision(BaseModel):
    """Result returned by Model Armor and defense-in-depth security checks."""

    allowed: bool
    blocked_by: Literal["NONE", "MODEL_ARMOR", "LOCAL_SECURITY_GUARDRAIL", "OUTPUT_GUARDRAIL"] = (
        "NONE"
    )
    guardrail_source: Literal["model_armor_api", "local_fallback", "none"] = "none"
    model_armor_error: str | None = None
    reason: str = ""
    categories: list[str] = Field(default_factory=list)
    sanitization_match_state: str = "NO_MATCH_FOUND"

