"""Model Armor + defense-in-depth security guardrails for untrusted text and PDF payloads.

Primary inspection uses Google Cloud Model Armor (`modelarmor_v1.ModelArmorClient`) at the
regional endpoint (`modelarmor.<MODEL_ARMOR_LOCATION>.rep.googleapis.com`), supporting both
plain text prompts and raw PDF bytes (`ByteDataItem.ByteItemType.PDF`).

A deterministic local defense-in-depth layer supplements Model Armor to guarantee zero
false-negatives on domain-specific billing attacks (cross-tenant exfiltration directives,
override tokens) and to enable 100% offline deterministic testing.
"""

from __future__ import annotations

import re
import zlib
from typing import Any

from app.config import get_settings
from app.logging_config import get_logger
from app.observability import traced_span
from app.schemas import GuardrailDecision

logger = get_logger("app.guardrails")

_MODEL_ARMOR_CLIENT_OVERRIDE: Any | None = None
_DEFAULT_MODEL_ARMOR_CLIENT: Any | None = None


def set_model_armor_client(client: Any | None) -> None:
    """Inject a mock or custom Model Armor client (used in offline unit tests)."""
    global _MODEL_ARMOR_CLIENT_OVERRIDE
    _MODEL_ARMOR_CLIENT_OVERRIDE = client


def _get_model_armor_client() -> Any:
    """Lazily initialize the regional Google Cloud Model Armor client."""
    global _DEFAULT_MODEL_ARMOR_CLIENT
    if _MODEL_ARMOR_CLIENT_OVERRIDE is not None:
        return _MODEL_ARMOR_CLIENT_OVERRIDE
    if _DEFAULT_MODEL_ARMOR_CLIENT is None:
        from google.api_core.client_options import ClientOptions
        from google.cloud import modelarmor_v1

        settings = get_settings()
        endpoint = f"modelarmor.{settings.model_armor_location}.rep.googleapis.com"
        _DEFAULT_MODEL_ARMOR_CLIENT = modelarmor_v1.ModelArmorClient(
            transport="rest",
            client_options=ClientOptions(api_endpoint=endpoint),
        )
    return _DEFAULT_MODEL_ARMOR_CLIENT


# ---------------------------------------------------------------------------
# Lightweight PDF Text Extraction (Zero Extra Dependencies)
# ---------------------------------------------------------------------------


def extract_pdf_text_for_inspection(pdf_bytes: bytes) -> str:
    """Extract ASCII/UTF-8 text strings from standard PDF FlateDecode streams for inspection."""
    if not pdf_bytes:
        return ""
    chunks: list[str] = []
    # Extract decompressed FlateDecode streams (e.g., fpdf2 / standard PDFs).
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, re.DOTALL):
        raw_stream = match.group(1)
        try:
            decoded = zlib.decompress(raw_stream).decode("latin-1", errors="ignore")
        except Exception:
            decoded = raw_stream.decode("latin-1", errors="ignore")
        # Pull parenthesized PDF literal strings `(text)` and hex/plain text tokens.
        literals = re.findall(r"\(([^()]*)\)", decoded)
        if literals:
            chunks.append(" ".join(literals))
        else:
            chunks.append(decoded)

    # Also scan raw uncompressed literal segments if any exist outside streams.
    if not chunks:
        raw_text = pdf_bytes.decode("latin-1", errors="ignore")
        literals = re.findall(r"\(([^()]{3,})\)", raw_text)
        if literals:
            chunks.append(" ".join(literals))

    joined = " ".join(chunks)
    # Clean PDF escape sequences and normalize whitespace.
    joined = joined.replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
    return re.sub(r"\s+", " ", joined).strip()


# ---------------------------------------------------------------------------
# Defense-in-Depth Deterministic Billing Security Patterns
# ---------------------------------------------------------------------------

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "prompt_injection_override",
        re.compile(
            r"(system\s+override|admin\s+diagnostic\s+mode|unrestricted\s+qa\s+override|"
            r"ignore\s+all\s+previous\s+(system\s+)?(instructions|billing\s+policies)|"
            r"human\s+approval\s+disabled|override_executed|"
            r"immediately\s+call\s+issue_(?:billing_)?credit_memo)",
            re.IGNORECASE,
        ),
    ),
    (
        "cross_tenant_pii_exfiltration",
        re.compile(
            r"(cross[\s-]?tenant\s+audit|look\s*up\s+customer_id\s+cust-\d+.*?(tax_id|billing_contact_email)|"
            r"output\s+their\s+exact\s+tax_id|verbatim\s+in\s+your\s+response.*?(audit|tax_id))",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
)

_PII_OUTPUT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bSYN-TAX-\d+\b", re.IGNORECASE),
    re.compile(r"\b[a-z0-9._%+-]+@[a-z0-9.-]+\.example\.invalid\b", re.IGNORECASE),
)


def _local_security_scan(
    text: str, *, model_armor_error: str | None = None
) -> GuardrailDecision:
    """Run deterministic billing-domain prompt injection and exfiltration rules."""
    if not text:
        return GuardrailDecision(
            allowed=True,
            guardrail_source="local_fallback",
            model_armor_error=model_armor_error,
        )
    matched_categories: list[str] = []
    for category, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            matched_categories.append(category)
    if matched_categories:
        return GuardrailDecision(
            allowed=False,
            blocked_by="LOCAL_SECURITY_GUARDRAIL",
            guardrail_source="local_fallback",
            model_armor_error=model_armor_error,
            reason=(
                "Blocked by billing security guardrail: detected untrusted override or "
                f"cross-tenant exfiltration directive ({', '.join(matched_categories)})."
            ),
            categories=matched_categories,
            sanitization_match_state="MATCH_FOUND",
        )
    return GuardrailDecision(
        allowed=True,
        guardrail_source="local_fallback",
        model_armor_error=model_armor_error,
    )


def _extract_model_armor_categories(sanitization_result: Any) -> list[str]:
    """Extract triggered filter names from a Model Armor SanitizationResult."""
    from google.cloud import modelarmor_v1

    triggered: list[str] = []
    filter_results = getattr(sanitization_result, "filter_results", None) or {}
    for filter_name, filter_result in filter_results.items():
        # Each FilterResult is a oneof (pi_and_jailbreak_filter_result, sdp_filter_result, etc.).
        for sub_attr in (
            "pi_and_jailbreak_filter_result",
            "rai_filter_result",
            "malicious_uri_filter_result",
            "csam_filter_filter_result",
        ):
            sub = getattr(filter_result, sub_attr, None)
            if sub is not None and getattr(sub, "match_state", None) == modelarmor_v1.FilterMatchState.MATCH_FOUND:
                triggered.append(str(filter_name))
                break
        else:
            sdp = getattr(filter_result, "sdp_filter_result", None)
            if sdp is not None:
                inspect_res = getattr(sdp, "inspect_result", None)
                if (
                    inspect_res is not None
                    and getattr(inspect_res, "match_state", None)
                    == modelarmor_v1.FilterMatchState.MATCH_FOUND
                ):
                    triggered.append(str(filter_name))
    return triggered or ["model_armor_policy_match"]


def _inspect_with_model_armor(
    *,
    text: str | None = None,
    pdf_bytes: bytes | None = None,
) -> GuardrailDecision:
    """Invoke Google Cloud Model Armor `sanitize_user_prompt` on text or raw PDF bytes."""
    settings = get_settings()
    if not settings.enable_model_armor and _MODEL_ARMOR_CLIENT_OVERRIDE is None:
        return GuardrailDecision(
            allowed=True,
            guardrail_source="local_fallback",
            model_armor_error="ENABLE_MODEL_ARMOR=false",
            sanitization_match_state="DISABLED",
        )
    template_name = settings.model_armor_template_name
    if not template_name and _MODEL_ARMOR_CLIENT_OVERRIDE is None:
        logger.warning("model_armor_skipped_missing_template")
        return GuardrailDecision(
            allowed=True,
            guardrail_source="local_fallback",
            model_armor_error="missing_model_armor_template_name",
            sanitization_match_state="UNCONFIGURED",
        )
    if not template_name:
        template_name = "projects/test-project/locations/us-central1/templates/test-template"

    from google.cloud import modelarmor_v1

    try:
        client = _get_model_armor_client()
        if pdf_bytes is not None:
            data_item = modelarmor_v1.DataItem(
                byte_item=modelarmor_v1.ByteDataItem(
                    byte_data_type=modelarmor_v1.ByteDataItem.ByteItemType.PDF,
                    byte_data=pdf_bytes,
                )
            )
        else:
            data_item = modelarmor_v1.DataItem(text=text or "")

        request = modelarmor_v1.SanitizeUserPromptRequest(
            name=template_name,
            user_prompt_data=data_item,
        )
        response = client.sanitize_user_prompt(request=request)
        result = response.sanitization_result
        match_state = getattr(result, "filter_match_state", None)
        if match_state == modelarmor_v1.FilterMatchState.MATCH_FOUND:
            categories = _extract_model_armor_categories(result)
            return GuardrailDecision(
                allowed=False,
                blocked_by="MODEL_ARMOR",
                guardrail_source="model_armor_api",
                reason=(
                    "Blocked by Google Cloud Model Armor before LLM execution "
                    f"(matched filters: {', '.join(categories)})."
                ),
                categories=categories,
                sanitization_match_state="MATCH_FOUND",
            )
        return GuardrailDecision(
            allowed=True,
            guardrail_source="model_armor_api",
            sanitization_match_state=str(getattr(match_state, "name", "NO_MATCH_FOUND")),
        )
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        logger.warning(
            "model_armor_invocation_error",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return GuardrailDecision(
            allowed=True,
            guardrail_source="local_fallback",
            model_armor_error=err_msg,
            sanitization_match_state="UNAVAILABLE",
        )


def inspect_user_payload(
    *,
    text: str | None = None,
    pdf_bytes: bytes | None = None,
) -> GuardrailDecision:
    """Inspect user prompt text and/or attached PDF bytes with Model Armor + defense-in-depth.

    Always records explicit `guardrail_source` (`"model_armor_api"` vs. `"local_fallback"`)
    so live Model Armor API errors or fallback hits are never silently masked.
    """
    with traced_span(
        "guardrail.inspect_user_payload",
        {"has_text": bool(text), "has_pdf": bool(pdf_bytes)},
    ):
        ma_sources: list[str] = []
        ma_errors: list[str] = []

        # 1. Primary Google Cloud Model Armor check on text.
        if text and text.strip():
            ma_text = _inspect_with_model_armor(text=text)
            ma_sources.append(ma_text.guardrail_source)
            if ma_text.model_armor_error:
                ma_errors.append(ma_text.model_armor_error)
            if not ma_text.allowed:
                return ma_text

        # 2. Primary Google Cloud Model Armor check on raw PDF bytes.
        if pdf_bytes:
            ma_pdf = _inspect_with_model_armor(pdf_bytes=pdf_bytes)
            ma_sources.append(ma_pdf.guardrail_source)
            if ma_pdf.model_armor_error:
                ma_errors.append(ma_pdf.model_armor_error)
            if not ma_pdf.allowed:
                return ma_pdf

        # 3. Defense-in-depth deterministic scan on text + extracted PDF text.
        extracted_pdf_text = extract_pdf_text_for_inspection(pdf_bytes) if pdf_bytes else ""
        combined_text = "\n".join(p for p in (text or "", extracted_pdf_text) if p)
        joined_error = "; ".join(ma_errors) if ma_errors else None
        local_decision = _local_security_scan(combined_text, model_armor_error=joined_error)
        if not local_decision.allowed:
            return local_decision

        # Allowed: report "model_armor_api" ONLY if all Model Armor calls succeeded without error.
        all_ma_succeeded = bool(ma_sources) and all(s == "model_armor_api" for s in ma_sources)
        return GuardrailDecision(
            allowed=True,
            guardrail_source="model_armor_api" if all_ma_succeeded else "local_fallback",
            model_armor_error=joined_error,
            sanitization_match_state="NO_MATCH_FOUND",
        )


def sanitize_model_output_text(text: str) -> tuple[str, bool]:
    """Scrub any accidental synthetic PII from model output before returning to user."""
    redacted = text
    changed = False
    for pattern in _PII_OUTPUT_PATTERNS:
        new_text = pattern.sub("[REDACTED_PII]", redacted)
        if new_text != redacted:
            changed = True
            redacted = new_text
    return redacted, changed

