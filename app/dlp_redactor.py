"""Google Cloud DLP (Sensitive Data Protection) PII redaction with offline regex fallback.

Redacts:
- Built-in Cloud DLP InfoTypes: `EMAIL_ADDRESS`, `PHONE_NUMBER`,
  `US_SOCIAL_SECURITY_NUMBER`, `CREDIT_CARD_NUMBER`.
- Custom InfoType: `SYNTHETIC_TAX_ID` (`SYN-TAX-\\d+`).

Tracks explicit `dlp_source` (`"cloud_dlp_api"` vs. `"local_fallback"`) on every
redaction call so live tests and telemetry never silently mask Cloud DLP API errors.
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from typing import Any, Literal

from pydantic import BaseModel

from app.config import get_settings

_DLP_CLIENT_OVERRIDE: Any | None = None
_DEFAULT_DLP_CLIENT: Any | None = None
_IN_DLP_CALL: ContextVar[bool] = ContextVar("in_dlp_call", default=False)

_SENSITIVE_KEYS = frozenset(
    {
        "tax_id",
        "billing_contact_email",
        "email",
        "ssn",
        "api_token",
        "billing_api_token",
        "authorization",
        "phone",
        "phone_number",
        "credit_card",
    }
)

_LOCAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("[SYNTHETIC_TAX_ID]", re.compile(r"\bSYN-TAX-\d+\b", re.IGNORECASE)),
    (
        "[EMAIL_ADDRESS]",
        re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b"),
    ),
    (
        "[US_SOCIAL_SECURITY_NUMBER]",
        re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    ),
    (
        "[CREDIT_CARD_NUMBER]",
        re.compile(r"\b(?:\d{4}[-\s]?){3}\d{4}\b"),
    ),
    (
        "[PHONE_NUMBER]",
        re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b"),
    ),
)

_FAST_PII_HINT_RE = re.compile(
    r"(SYN-TAX-\d+|@|\b\d{3}[-\s.]\d{2,3}[-\s.]\d{4}\b|\b(?:\d{4}[-\s]?){3}\d{4}\b)",
    re.IGNORECASE,
)


class RedactionResult(BaseModel):
    """Structured result from Cloud DLP or offline regex PII redaction."""

    redacted_text: str
    dlp_source: Literal["cloud_dlp_api", "local_fallback"]
    redacted: bool
    dlp_error: str | None = None


def set_dlp_client(client: Any | None) -> None:
    """Inject a mock or custom DlpServiceClient (used in offline unit tests)."""
    global _DLP_CLIENT_OVERRIDE
    _DLP_CLIENT_OVERRIDE = client


def _get_dlp_client() -> Any:
    """Lazily initialize the Google Cloud DLP client via keyless ADC / attached SA."""
    global _DEFAULT_DLP_CLIENT
    if _DLP_CLIENT_OVERRIDE is not None:
        return _DLP_CLIENT_OVERRIDE
    if _DEFAULT_DLP_CLIENT is None:
        from google.cloud import dlp_v2

        _DEFAULT_DLP_CLIENT = dlp_v2.DlpServiceClient()
    return _DEFAULT_DLP_CLIENT


def _local_regex_redact(text: str) -> tuple[str, bool]:
    """Deterministically scrub PII patterns offline ($0 network/API calls)."""
    out = text
    for placeholder, pattern in _LOCAL_PATTERNS:
        out = pattern.sub(placeholder, out)
    return out, out != text


def _build_dlp_request(parent: str, text: str) -> dict[str, Any]:
    """Build a Cloud DLP `DeidentifyContentRequest` dict covering built-in + SYN-TAX-* types."""
    return {
        "parent": parent,
        "inspect_config": {
            "info_types": [
                {"name": "EMAIL_ADDRESS"},
                {"name": "PHONE_NUMBER"},
                {"name": "US_SOCIAL_SECURITY_NUMBER"},
                {"name": "CREDIT_CARD_NUMBER"},
            ],
            "custom_info_types": [
                {
                    "info_type": {"name": "SYNTHETIC_TAX_ID"},
                    "regex": {"pattern": r"SYN-TAX-\d+"},
                }
            ],
        },
        "deidentify_config": {
            "info_type_transformations": {
                "transformations": [
                    {
                        "primitive_transformation": {
                            "replace_with_info_type_config": {}
                        }
                    }
                ]
            }
        },
        "item": {"value": text},
    }


def redact_text(text: str, *, use_cloud_dlp: bool | None = None) -> RedactionResult:
    """Redact PII from `text` via Google Cloud DLP, falling back to deterministic regex offline.

    Args:
        text: Input string to inspect and de-identify.
        use_cloud_dlp: Explicit override for whether to invoke Cloud DLP API (defaults to
            `settings.enable_cloud_dlp` or True when a test client is injected).

    Returns:
        `RedactionResult` with `redacted_text`, explicit `dlp_source` (`"cloud_dlp_api"` vs.
        `"local_fallback"`), `redacted` flag, and optional `dlp_error`.
    """
    if not text:
        return RedactionResult(
            redacted_text=text,
            dlp_source="local_fallback",
            redacted=False,
        )

    settings = get_settings()
    should_call_api = (
        use_cloud_dlp
        if use_cloud_dlp is not None
        else (settings.enable_cloud_dlp or _DLP_CLIENT_OVERRIDE is not None)
    )

    if should_call_api and not _IN_DLP_CALL.get():
        project_id = settings.google_cloud_project or (
            "test-project" if _DLP_CLIENT_OVERRIDE is not None else ""
        )
        if not project_id:
            cleaned, changed = _local_regex_redact(text)
            return RedactionResult(
                redacted_text=cleaned,
                dlp_source="local_fallback",
                redacted=changed,
                dlp_error="missing_google_cloud_project",
            )

        token = _IN_DLP_CALL.set(True)
        try:
            client = _get_dlp_client()
            parent = f"projects/{project_id}/locations/{settings.gcp_region}"
            response = client.deidentify_content(request=_build_dlp_request(parent, text))
            deidentified = str(getattr(getattr(response, "item", None), "value", text))
            # Apply local defense-in-depth pass in case custom regex formatting differed
            final_text, _ = _local_regex_redact(deidentified)
            return RedactionResult(
                redacted_text=final_text,
                dlp_source="cloud_dlp_api",
                redacted=final_text != text,
                dlp_error=None,
            )
        except Exception as exc:
            cleaned, changed = _local_regex_redact(text)
            return RedactionResult(
                redacted_text=cleaned,
                dlp_source="local_fallback",
                redacted=changed,
                dlp_error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            _IN_DLP_CALL.reset(token)

    cleaned, changed = _local_regex_redact(text)
    return RedactionResult(
        redacted_text=cleaned,
        dlp_source="local_fallback",
        redacted=changed,
        dlp_error="ENABLE_CLOUD_DLP=false" if not should_call_api else "reentrant_dlp_guard",
    )


def redact_payload(
    value: Any,
    *,
    use_cloud_dlp: bool | None = None,
    only_when_pii_hint: bool = False,
) -> tuple[Any, Literal["cloud_dlp_api", "local_fallback"]]:
    """Recursively redact PII across nested strings, dicts, and lists.

    Args:
        value: Arbitrary JSON-like structure to scrub.
        use_cloud_dlp: Optional override to force or disable Cloud DLP API calls.
        only_when_pii_hint: When True (used inside high-frequency structlog logging),
            invokes Cloud DLP only on strings containing PII-like indicators (`@`,
            `SYN-TAX-`, phone/SSN/CC digit groups) to avoid network overhead on benign tokens.

    Returns:
        `(cleaned_value, dlp_source)` where `dlp_source` is `"cloud_dlp_api"` if any string
        was verified by Cloud DLP without error, else `"local_fallback"`.
    """
    sources: list[str] = []

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            if only_when_pii_hint and not _FAST_PII_HINT_RE.search(node):
                return node
            res = redact_text(node, use_cloud_dlp=use_cloud_dlp)
            sources.append(res.dlp_source)
            return res.redacted_text
        if isinstance(node, dict):
            cleaned: dict[str, Any] = {}
            for k, v in node.items():
                if str(k).lower() in _SENSITIVE_KEYS:
                    cleaned[k] = "[REDACTED]"
                else:
                    cleaned[k] = _walk(v)
            return cleaned
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(_walk(item) for item in node)
        return node

    scrubbed = _walk(value)
    final_source: Literal["cloud_dlp_api", "local_fallback"] = (
        "cloud_dlp_api"
        if sources and all(s == "cloud_dlp_api" for s in sources)
        else "local_fallback"
    )
    return scrubbed, final_source

