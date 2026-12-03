"""Structured JSON logging via structlog wired to Cloud DLP PII redaction (zero print() in app/)."""

from __future__ import annotations

import logging
import sys
from typing import Any

import structlog

from app.dlp_redactor import redact_payload


def redact_pii_value(value: Any, *, use_cloud_dlp: bool | None = None) -> Any:
    """Recursively scrub PII from structured log payloads via Cloud DLP / local fallback."""
    scrubbed, _ = redact_payload(
        value,
        use_cloud_dlp=use_cloud_dlp,
        only_when_pii_hint=True,
    )
    return scrubbed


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
