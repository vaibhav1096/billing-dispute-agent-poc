"""OpenTelemetry distributed tracing and per-model ADK token attribution plugin.

Links incoming dispute queries -> sub-agents -> tool executions. Defaults to local
in-process tracing when offline or in pytest; enables CloudTraceSpanExporter when
`ENABLE_CLOUD_TRACE=true` or running on Cloud Run (`K_SERVICE` present).

`TokenAttributionPlugin` hooks `after_model_callback` on BOTH the root coordinator and
nested `AgentTool` sub-agents (which inherit parent plugins) into a task-isolated
`ContextVar`, ensuring exact per-model SKU attribution (`fast_model` vs. `reasoning_model`)
without dropping nested sub-agent token counts.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from app.config import get_settings
from app.logging_config import get_logger, redact_pii_value

logger = get_logger("app.observability")

_TRACER_INITIALIZED = False


def configure_tracing(force_cloud_trace: bool | None = None) -> trace.Tracer:
    """Initialize OpenTelemetry TracerProvider with Cloud Trace exporter when enabled."""
    global _TRACER_INITIALIZED
    if not _TRACER_INITIALIZED:
        settings = get_settings()
        use_cloud_trace = (
            force_cloud_trace
            if force_cloud_trace is not None
            else (settings.enable_cloud_trace or bool(os.environ.get("K_SERVICE")))
        )
        resource = Resource.create(
            {
                "service.name": "billing-dispute-agent-poc",
                "service.version": settings.run_version,
            }
        )
        provider = TracerProvider(resource=resource)
        if use_cloud_trace and settings.google_cloud_project:
            try:
                from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter

                exporter = CloudTraceSpanExporter(project_id=settings.google_cloud_project)
                provider.add_span_processor(BatchSpanProcessor(exporter))
                logger.info(
                    "cloud_trace_exporter_enabled",
                    project_id=settings.google_cloud_project,
                )
            except Exception as exc:  # pragma: no cover - defensive runtime fallback
                logger.warning(
                    "cloud_trace_exporter_unavailable",
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
        trace.set_tracer_provider(provider)
        _TRACER_INITIALIZED = True
    return trace.get_tracer("billing_dispute_agent")


@contextmanager
def traced_span(name: str, attributes: dict[str, Any] | None = None) -> Iterator[trace.Span]:
    """Context manager emitting an OpenTelemetry span with PII-safe attributes."""
    tracer = configure_tracing()
    with tracer.start_as_current_span(name) as span:
        if attributes:
            for key, val in attributes.items():
                safe_val = redact_pii_value(val)
                if isinstance(safe_val, (str, bool, int, float)):
                    span.set_attribute(key, safe_val)
                else:
                    span.set_attribute(key, str(safe_val)[:512])
        yield span


# ---------------------------------------------------------------------------
# Task-Isolated Per-Model Token Attribution (Root + Nested AgentTool Sub-Agents)
# ---------------------------------------------------------------------------


def _empty_model_bucket(model_id: str) -> dict[str, Any]:
    return {
        "model_id": model_id,
        "calls": 0,
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "reasoning_tokens": 0,
        "output_tokens": 0,
    }


def _new_attribution_state() -> dict[str, Any]:
    settings = get_settings()
    return {
        "fast_model": _empty_model_bucket(settings.fast_model),
        "reasoning_model": _empty_model_bucket(settings.reasoning_model),
        "by_agent": {},
        "cache_names": [],
    }


_TOKEN_ATTRIBUTION_VAR: ContextVar[dict[str, Any] | None] = ContextVar(
    "token_attribution", default=None
)


def reset_token_attribution() -> dict[str, Any]:
    """Reset task-local per-model token attribution state before each run."""
    state = _new_attribution_state()
    _TOKEN_ATTRIBUTION_VAR.set(state)
    return state


def get_token_attribution() -> dict[str, Any]:
    """Return current task-local per-model token attribution snapshot."""
    state = _TOKEN_ATTRIBUTION_VAR.get()
    if state is None:
        return _new_attribution_state()
    return state


def _classify_model_bucket(agent_name: str, model_version: str | None) -> tuple[str, str]:
    """Classify an LLM call into ('fast_model' | 'reasoning_model', resolved_model_id)."""
    settings = get_settings()
    mv = (model_version or "").strip()
    mv_lower = mv.lower()
    if (
        agent_name == "dispute_adjudicator_agent"
        or "pro" in mv_lower
        or (mv and mv == settings.reasoning_model)
    ):
        return "reasoning_model", mv or settings.reasoning_model
    return "fast_model", mv or settings.fast_model


def record_llm_usage(
    *,
    agent_name: str,
    model_version: str | None,
    prompt_tokens: int,
    cached_tokens: int,
    reasoning_tokens: int,
    output_tokens: int,
    cache_name: str | None = None,
) -> None:
    """Accumulate one completed LLM turn into task-local per-model and per-agent buckets."""
    state = _TOKEN_ATTRIBUTION_VAR.get()
    if state is None:
        state = _new_attribution_state()
        _TOKEN_ATTRIBUTION_VAR.set(state)

    bucket_key, resolved_model = _classify_model_bucket(agent_name, model_version)
    bucket = state[bucket_key]
    bucket["model_id"] = resolved_model
    bucket["calls"] += 1
    bucket["prompt_tokens"] += int(prompt_tokens)
    bucket["cached_tokens"] += int(cached_tokens)
    bucket["reasoning_tokens"] += int(reasoning_tokens)
    bucket["output_tokens"] += int(output_tokens)

    agent_bucket = state["by_agent"].setdefault(
        agent_name,
        {
            "model_bucket": bucket_key,
            "model_id": resolved_model,
            "calls": 0,
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
            "output_tokens": 0,
        },
    )
    agent_bucket["calls"] += 1
    agent_bucket["prompt_tokens"] += int(prompt_tokens)
    agent_bucket["cached_tokens"] += int(cached_tokens)
    agent_bucket["reasoning_tokens"] += int(reasoning_tokens)
    agent_bucket["output_tokens"] += int(output_tokens)

    if cache_name and cache_name not in state["cache_names"]:
        state["cache_names"].append(cache_name)


class TokenAttributionPlugin(BasePlugin):
    """ADK Plugin capturing exact per-model token usage across root and nested sub-agents."""

    def __init__(self) -> None:
        super().__init__(name="token_attribution_plugin")

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        um = getattr(llm_response, "usage_metadata", None)
        if um is None:
            return None

        cache_meta = getattr(llm_response, "cache_metadata", None)
        cache_name = getattr(cache_meta, "cache_name", None) if cache_meta else None
        record_llm_usage(
            agent_name=getattr(callback_context, "agent_name", "unknown"),
            model_version=getattr(llm_response, "model_version", None),
            prompt_tokens=int(getattr(um, "prompt_token_count", 0) or 0),
            cached_tokens=int(getattr(um, "cached_content_token_count", 0) or 0),
            reasoning_tokens=int(getattr(um, "thoughts_token_count", 0) or 0),
            output_tokens=int(getattr(um, "candidates_token_count", 0) or 0),
            cache_name=str(cache_name) if cache_name else None,
        )
        return None
