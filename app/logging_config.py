"""Structured JSON logging via structlog with baseline PII scrubbing (no print() in app/)."""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

import structlog

_TAX_ID_RE = re.compile(r"\bSYN-TAX-\d+\b", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_SENSITIVE_KEYS = frozenset({"tax_id", "billing_contact_email", "email", "ssn", "api_token"})


def _redact_string(value: str) -> str:
    value = _TAX_ID_RE.sub("[REDACTED_TAX_ID]", value)
    value = _EMAIL_RE.sub("[REDACTED_EMAIL]", value)
    return value


def redact_pii_value(value: Any) -> Any:
    """Recursively scrub synthetic PII patterns from structured log payloads."""
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if str(k).lower() in _SENSITIVE_KEYS:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = redact_pii_value(v)
        return cleaned
    if isinstance(value, list):
        return [redact_pii_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_pii_value(item) for item in value)
    return value


def _scrub_pii_processor(
    _logger: Any, _method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Structlog processor ensuring raw PII never reaches stdout or Cloud Logging."""
    return redact_pii_value(event_dict)


_CONFIGURED = False


def configure_logging(level: int = logging.INFO) -> None:
    """Configure structlog to emit clean single-line JSON records."""
    global _CONFIGURED
    if _CONFIGURED:
        return

    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=level,
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.add_log_level,
            _scrub_pii_processor,
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )
    _CONFIGURED = True


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Return a configured structlog JSON logger bound to `name`."""
    configure_logging()
    return structlog.get_logger(name)

