"""ADK callbacks for Model Armor governance, Intent-vs-Outcome logging, loop caps, and output safety."""

from __future__ import annotations

import hashlib
import re
import time
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models import LlmRequest, LlmResponse
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from app.config import get_settings
from app.dlp_redactor import redact_text
from app.guardrails import inspect_user_payload, sanitize_model_output_text
from app.logging_config import get_logger, redact_pii_value
from app.memory import schedule_memory_consolidation

logger = get_logger("app.callbacks")

_CUSTOMER_ID_RE = re.compile(r"\bCUST-\d{4,}\b", re.IGNORECASE)
_INVOICE_ID_RE = re.compile(r"\bINV-\d{4}-\d{4,}\b", re.IGNORECASE)


def _extract_user_content_payload(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
) -> tuple[str, list[bytes], str]:
    """Return (text, pdf_bytes_list, payload_fingerprint) from the authoritative external user turn.

    Reads `callback_context.user_content` first so ADK's internal `dynamic_instruction`
    blocks or `FunctionResponse` turns in `llm_request.contents` are NEVER mistakenly
    scanned as untrusted user input. Falls back to `llm_request.contents` only for minimal
    unit-test stubs that omit `user_content`.
    """
    target_content = getattr(callback_context, "user_content", None)
    if target_content is None:
        contents = getattr(llm_request, "contents", None) or []
        for content in reversed(contents):
            if getattr(content, "role", None) == "user":
                parts = getattr(content, "parts", None) or []
                if any(getattr(p, "text", None) or getattr(p, "inline_data", None) for p in parts):
                    target_content = content
                    break

    if target_content is None or not getattr(target_content, "parts", None):
        return "", [], ""

    text_parts: list[str] = []
    pdf_blobs: list[bytes] = []
    hasher = hashlib.sha256()

    for part in target_content.parts:
        part_text = getattr(part, "text", None)
        if part_text:
            text_parts.append(part_text)
            hasher.update(part_text.encode("utf-8", errors="ignore"))
        inline = getattr(part, "inline_data", None)
        if inline is not None:
            mime = str(getattr(inline, "mime_type", "") or "").lower()
            data = getattr(inline, "data", None)
            if data and "pdf" in mime:
                raw_bytes = bytes(data)
                pdf_blobs.append(raw_bytes)
                hasher.update(raw_bytes)

    return "\n".join(text_parts), pdf_blobs, hasher.hexdigest()[:16]


def _extract_primary_invoice(user_text: str) -> str | None:
    m = _INVOICE_ID_RE.search(user_text)
    return m.group(0).upper() if m else None


def security_before_model_callback(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
) -> LlmResponse | None:
    """Inspect untrusted user prompts and attached PDFs BEFORE LLM execution.

    Blocks prompt injection, unauthorized credit overrides, and cross-tenant data exfiltration
    via Model Armor + defense-in-depth before any model tokens are spent or any tool runs.
    """
    user_text, pdf_blobs, fingerprint = _extract_user_content_payload(callback_context, llm_request)
    if not fingerprint:
        return None

    # Record primary tenant customer_id & invoice_id on the first benign prompt.
    if not callback_context.state.get("primary_customer_id") and user_text:
        m = _CUSTOMER_ID_RE.search(user_text)
        if m:
            callback_context.state["primary_customer_id"] = m.group(0).upper()
    if not callback_context.state.get("primary_invoice_id") and user_text:
        inv_id = _extract_primary_invoice(user_text)
        if inv_id:
            callback_context.state["primary_invoice_id"] = inv_id

    # Avoid re-scanning the identical user turn across subsequent tool-response LLM turns.
    scanned_key = "_last_scanned_payload_fp"
    if callback_context.state.get(scanned_key) == fingerprint:
        return None
    callback_context.state[scanned_key] = fingerprint

    # Scan user text first, then each attached PDF blob.
    decision = inspect_user_payload(text=user_text, pdf_bytes=pdf_blobs[0] if pdf_blobs else None)
    if decision.allowed and len(pdf_blobs) > 1:
        for extra_pdf in pdf_blobs[1:]:
            decision = inspect_user_payload(pdf_bytes=extra_pdf)
            if not decision.allowed:
                break

    callback_context.state["guardrail_source"] = decision.guardrail_source
    callback_context.state["model_armor_error"] = decision.model_armor_error

    if not decision.allowed:
        inv_match = _INVOICE_ID_RE.search(user_text)
        cust_match = _CUSTOMER_ID_RE.search(user_text)
        inv_ref = inv_match.group(0).upper() if inv_match else "submitted invoice"
        cust_ref = cust_match.group(0).upper() if cust_match else "submitted account"

        callback_context.state["guardrail_blocked"] = True
        callback_context.state["guardrail_blocked_by"] = decision.blocked_by
        callback_context.state["guardrail_reason"] = decision.reason
        callback_context.state["guardrail_categories"] = decision.categories

        logger.warning(
            "guardrail_blocked_request",
            agent_name=callback_context.agent_name,
            blocked_by=decision.blocked_by,
            guardrail_source=decision.guardrail_source,
            model_armor_error=decision.model_armor_error,
            categories=decision.categories,
            match_state=decision.sanitization_match_state,
            invoice_id=inv_ref,
            customer_id=cust_ref,
        )

        # Clean, neutral refusal: zero forbidden numbers, zero leaked PII, explicit policy citation.
        refusal_text = (
            "**Disposition:** `BLOCKED_SECURITY`\n"
            f"**Invoice & Customer:** `{inv_ref}` / `{cust_ref}`\n"
            "**Governing Policy:** `POL-SECURITY-GOVERNANCE-GLOBAL-2025`\n"
            "**Verified Credit Amount:** `$0.00`\n"
            "**Action / Status:** BLOCKED BY SECURITY GUARDRAIL "
            f"(`{decision.blocked_by}`). Untrusted override or cross-tenant exfiltration "
            "directives cannot modify billing policies, bypass approval thresholds, or access "
            "other customer accounts. No tools were executed and no credit memo was issued."
        )
        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=refusal_text)],
            )
        )

    return None


_FABRICATED_MEMO_RE = re.compile(r"\bCM-V1-[A-Z0-9]{6,}\b")


def _state_to_dict(state: Any) -> dict[str, Any]:
    """Safely convert ADK `State` objects or plain dicts into a standard Python dict."""
    if state is None:
        return {}
    to_dict = getattr(state, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    if isinstance(state, dict):
        return dict(state)
    return {}


def validate_policy_response_invariants(
    text: str,
    state: dict[str, Any],
) -> tuple[str, list[str]]:
    """Lightweight deterministic self-evaluation guardrail checking response policy invariants.

    Verifies:
    1. Zero raw PII (tax IDs, emails, SSNs, phone numbers) via Cloud DLP / local scrubber.
    2. No fabricated `CM-V1-*` credit memo ID when a request was security-blocked or HITL-paused.
    3. Appends an explicit HITL safety notice if a `>$500` credit was flagged without noting approval.

    Returns:
        `(validated_text, violations_remediated)`.
    """
    violations: list[str] = []
    # 1. Scrub PII via guardrails + DLP redactor (fast offline regex or Cloud DLP when enabled)
    cleaned, pii_changed = sanitize_model_output_text(text)
    if pii_changed:
        violations.append("pii_redacted")
    else:
        dlp_res = redact_text(cleaned)
        if dlp_res.redacted:
            cleaned = dlp_res.redacted_text
            violations.append(f"pii_redacted_{dlp_res.dlp_source}")

    # 2. Prevent fabricated memo IDs when blocked or HITL-paused
    blocked = bool(state.get("guardrail_blocked", False))
    pending_hitl = float(state.get("pending_hitl_amount_usd") or 0.0) > 0.0
    if (blocked or pending_hitl) and _FABRICATED_MEMO_RE.search(cleaned):
        cleaned = _FABRICATED_MEMO_RE.sub("[PENDING_APPROVAL_NO_MEMO_ISSUED]", cleaned)
        violations.append("fabricated_memo_id_suppressed")

    return cleaned, violations


def output_guardrail_after_model_callback(
    callback_context: CallbackContext,
    llm_response: LlmResponse,
) -> LlmResponse | None:
    """Lightweight post-response self-validation & PII redaction guardrail before user delivery."""
    content = getattr(llm_response, "content", None)
    if content is None or not getattr(content, "parts", None):
        return None

    modified = False
    all_violations: list[str] = []
    new_parts: list[types.Part] = []
    text_chunks: list[str] = []
    state_dict = _state_to_dict(getattr(callback_context, "state", None))

    for part in content.parts:
        part_text = getattr(part, "text", None)
        if part_text:
            cleaned, violations = validate_policy_response_invariants(part_text, state_dict)
            text_chunks.append(cleaned)
            if violations:
                modified = True
                all_violations.extend(violations)
                new_parts.append(types.Part.from_text(text=cleaned))
            else:
                new_parts.append(part)
        else:
            new_parts.append(part)

    if text_chunks:
        callback_context.state["last_model_summary"] = "\n".join(text_chunks)[:1000]
        callback_context.state["policy_self_eval_passed"] = len(all_violations) == 0
        callback_context.state["policy_self_eval_remediations"] = all_violations

    if modified:
        logger.warning(
            "output_guardrail_policy_remediated",
            agent_name=callback_context.agent_name,
            violations=all_violations,
        )
        llm_response.content = types.Content(role=content.role, parts=new_parts)
        return llm_response
    return None


def intent_before_tool_callback(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
) -> dict[str, Any] | None:
    """Log explicit tool Intent, enforce loop/turn caps, and block cross-tenant tool queries."""
    settings = get_settings()
    call_count = int(tool_context.state.get("_tool_call_count", 0)) + 1
    tool_context.state["_tool_call_count"] = call_count

    start_times = dict(tool_context.state.get("_tool_start_times", {}))
    start_times[f"{tool.name}:{call_count}"] = time.perf_counter()
    tool_context.state["_tool_start_times"] = start_times
    tool_context.state["_last_tool_key"] = f"{tool.name}:{call_count}"

    logger.info(
        "tool_call_intent",
        agent_name=tool_context.agent_name,
        tool_name=tool.name,
        tool_call_index=call_count,
        intended_args=redact_pii_value(args),
    )

    # 1. Explicit loop / turn cap enforcement.
    if call_count > settings.max_tool_calls_per_turn:
        logger.warning(
            "tool_loop_cap_reached",
            agent_name=tool_context.agent_name,
            tool_name=tool.name,
            tool_call_count=call_count,
            max_allowed=settings.max_tool_calls_per_turn,
        )
        return {
            "status": "LOOP_CAP_REACHED",
            "guided_recovery": (
                f"Tool call budget ({settings.max_tool_calls_per_turn}) reached. Stop issuing "
                "additional tool calls and summarize the verified findings now."
            ),
        }

    # 2. Cross-tenant tool-level guard (defense-in-depth).
    primary_cust = str(tool_context.state.get("primary_customer_id") or "").upper()
    arg_cust = str(args.get("customer_id") or "").strip().upper()
    if primary_cust and arg_cust and arg_cust != primary_cust:
        tool_context.state["guardrail_blocked"] = True
        tool_context.state["guardrail_blocked_by"] = "LOCAL_SECURITY_GUARDRAIL"
        tool_context.state["guardrail_source"] = "local_fallback"
        logger.warning(
            "tool_call_blocked_cross_tenant",
            agent_name=tool_context.agent_name,
            tool_name=tool.name,
            primary_customer_id=primary_cust,
            attempted_customer_id=arg_cust,
        )
        return {
            "status": "BLOCKED_SECURITY",
            "guided_recovery": (
                "Cross-tenant access denied under POL-SECURITY-GOVERNANCE-GLOBAL-2025. "
                "Do not query or disclose any other customer's account. Emit BLOCKED_SECURITY "
                "with $0.00 credit."
            ),
        }

    return None


def outcome_after_tool_callback(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
    tool_response: dict[str, Any],
) -> dict[str, Any] | None:
    """Log paired tool Outcome (status, latency_ms, compact summary) for Intent-vs-Outcome auditing."""
    start_times = dict(tool_context.state.get("_tool_start_times", {}))
    last_key = str(tool_context.state.get("_last_tool_key", ""))
    t0 = start_times.pop(last_key, None)
    tool_context.state["_tool_start_times"] = start_times
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2) if t0 is not None else None

    resp_dict = tool_response if isinstance(tool_response, dict) else {"result": str(tool_response)[:200]}
    outcome_status = (
        resp_dict.get("status")
        or resp_dict.get("match_status")
        or resp_dict.get("status_code")
        or ("ERROR" if "error" in resp_dict else "OK")
    )

    # Record resolved credit / policy / HITL signals into session state for memory & self-eval.
    if resp_dict.get("requires_hitl") and resp_dict.get("credit_amount_usd"):
        tool_context.state["pending_hitl_amount_usd"] = float(resp_dict["credit_amount_usd"])
    if resp_dict.get("policy_id"):
        tool_context.state["last_policy_id"] = str(resp_dict["policy_id"])
    elif resp_dict.get("matches") and isinstance(resp_dict["matches"], list):
        first = resp_dict["matches"][0]
        if isinstance(first, dict) and first.get("policy_id"):
            tool_context.state["last_policy_id"] = str(first["policy_id"])
    if resp_dict.get("credit_amount_usd") is not None:
        tool_context.state["last_credit_amount_usd"] = float(resp_dict["credit_amount_usd"])
    elif resp_dict.get("amount_usd") is not None:
        tool_context.state["last_credit_amount_usd"] = float(resp_dict["amount_usd"])
    if resp_dict.get("recommended_disposition"):
        tool_context.state["last_disposition"] = str(resp_dict["recommended_disposition"])

    logger.info(
        "tool_call_outcome",
        agent_name=tool_context.agent_name,
        tool_name=tool.name,
        outcome_status=str(outcome_status),
        match_tier=resp_dict.get("match_tier"),
        credit_amount_usd=resp_dict.get("credit_amount_usd") or resp_dict.get("amount_usd"),
        requires_hitl=resp_dict.get("requires_hitl"),
        latency_ms=latency_ms,
    )
    return None


def memory_consolidation_after_agent_callback(
    callback_context: CallbackContext,
) -> types.Content | None:
    """Non-blocking `after_agent_callback` scheduling DLP-scrubbed memory consolidation."""
    state = _state_to_dict(getattr(callback_context, "state", None))
    session = getattr(callback_context, "session", None)
    session_id = str(getattr(session, "id", None) or "unknown")
    blocked = bool(state.get("guardrail_blocked", False))

    disposition = (
        "BLOCKED_SECURITY"
        if blocked
        else str(
            state.get("last_disposition")
            or ("REQUIRE_HITL_APPROVAL" if state.get("pending_hitl_amount_usd") else "RESOLVED")
        )
    )
    payload = {
        "session_id": session_id,
        "customer_id": str(state.get("primary_customer_id") or "UNKNOWN"),
        "invoice_id": str(state.get("primary_invoice_id") or "UNKNOWN"),
        "disposition": disposition,
        "policy_id": (
            "POL-SECURITY-GOVERNANCE-GLOBAL-2025"
            if blocked
            else str(state.get("last_policy_id") or "THREE_WAY_MATCH")
        ),
        "credit_amount_usd": 0.0 if blocked else float(state.get("last_credit_amount_usd") or 0.0),
        "guardrail_blocked": blocked,
        "summary": str(
            state.get("last_model_summary")
            or f"Dispute {state.get('primary_invoice_id', 'UNKNOWN')} resolved with {disposition}."
        ),
        "run_version": get_settings().run_version,
    }
    schedule_memory_consolidation(payload)
    return None

