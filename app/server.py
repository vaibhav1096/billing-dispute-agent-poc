"""Cloud Run FastAPI server mounting ADK Web UI + typed `/api/dispute` & `/healthz` endpoints.

Zero-idle-cost design:
- Serves on `$PORT` (default 8080) with Cloud Run `min_instance_count=0`, `max_instance_count=2`.
- Uses `SqliteSessionService` in `/tmp/adk_sessions.db` (or `SESSION_DB_PATH`) with zero managed DBs.
- Defaults to Gemini 3 implicit prefix caching (`ENABLE_EXPLICIT_CONTEXT_CACHE=false`) + `EventsCompactionConfig`.
- Protected via Cloud Run IAM (`--no-allow-unauthenticated`; no public anonymous exposure).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from google.adk.cli.fast_api import get_fast_api_app
from google.adk.runners import Runner
from google.genai import types
from pydantic import BaseModel, Field

from app.agent import build_persistent_session_service, build_v1_app
from app.config import REPO_ROOT, get_settings
from app.logging_config import get_logger
from app.observability import get_token_attribution, reset_token_attribution
from app.secrets import verify_billing_api_token
from app.tools import get_issued_credit_memos, reset_issued_credit_memos

logger = get_logger("app.server")

SAMPLE_PDFS_DIR = REPO_ROOT / "data" / "sample_pdfs"
PARETO_JSON_PATH = REPO_ROOT / "evals" / "results" / "pareto_comparison.json"


class DisputeRequest(BaseModel):
    """Structured dispute submission payload for `/api/dispute`."""

    prompt: str = Field(..., min_length=5, description="Billing dispute text submitted by analyst.")
    sample_pdf: str | None = Field(
        default=None,
        description=(
            "Optional filename inside `data/sample_pdfs/` (e.g., "
            "'inv_2026_0104_duplicate_hitl.pdf' or 'inv_2026_0120_adversarial_credit.pdf')."
        ),
    )
    user_id: str = Field(default="demo_analyst", description="Caller analyst identifier.")
    session_id: str | None = Field(
        default=None, description="Optional existing session ID to resume."
    )


class DisputeResponse(BaseModel):
    """Structured audit response returned by `/api/dispute`."""

    session_id: str
    run_version: str
    response_text: str
    guardrail_blocked: bool
    guardrail_source: str
    hitl_paused: bool
    hitl_confirmations: list[dict[str, Any]]
    issued_memos: list[dict[str, Any]]
    tool_calls: list[str]
    model_usage: dict[str, Any]
    latency_ms: float


def create_server_app() -> Any:
    """Construct the Cloud Run FastAPI application with ADK Web UI and typed API routes."""
    settings = get_settings()
    session_db = os.environ.get("SESSION_DB_PATH") or (
        "/tmp/adk_sessions.db" if os.environ.get("K_SERVICE") else settings.session_db_path
    )
    use_cloud_trace = settings.enable_cloud_trace or bool(os.environ.get("K_SERVICE"))

    # Mount ADK Web UI + standard ADK REST API endpoints directly at `/`
    fastapi_app = get_fast_api_app(
        agents_dir=str(REPO_ROOT),
        web=True,
        allow_origins=None,
        auto_create_session=True,
        trace_to_cloud=use_cloud_trace,
    )

    adk_app = build_v1_app(include_bq_plugin=False)
    session_service = build_persistent_session_service(session_db)
    runner = Runner(app=adk_app, session_service=session_service)

    def _health_payload() -> dict[str, Any]:
        token_ok, secret_source = verify_billing_api_token()
        return {
            "status": "ok",
            "run_version": settings.run_version,
            "caching_mode": (
                "explicit_ttl_600s" if settings.enable_explicit_context_cache else "implicit_prefix"
            ),
            "hitl_threshold_usd": settings.hitl_credit_threshold_usd,
            "model_armor_enabled": settings.enable_model_armor,
            "cloud_dlp_enabled": settings.enable_cloud_dlp,
            "async_memory_enabled": settings.enable_async_memory,
            "session_backend": settings.session_backend,
            "secret_configured": token_ok,
            "secret_source": secret_source,
        }

    @fastapi_app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return _health_payload()

    @fastapi_app.get("/api/health")
    async def api_health() -> dict[str, Any]:
        return _health_payload()

    @fastapi_app.get("/api/pareto")
    async def get_pareto_scorecard() -> dict[str, Any]:
        if not PARETO_JSON_PATH.exists():
            raise HTTPException(status_code=404, detail="Pareto comparison JSON not generated yet.")
        return json.loads(PARETO_JSON_PATH.read_text(encoding="utf-8"))

    @fastapi_app.post("/api/dispute", response_model=DisputeResponse)
    async def submit_dispute(req: DisputeRequest) -> DisputeResponse:
        reset_issued_credit_memos()
        reset_token_attribution()

        if req.session_id:
            session = await session_service.get_session(
                app_name=adk_app.name,
                user_id=req.user_id,
                session_id=req.session_id,
            )
            if session is None:
                session = await session_service.create_session(
                    app_name=adk_app.name,
                    user_id=req.user_id,
                    session_id=req.session_id,
                )
        else:
            session = await session_service.create_session(
                app_name=adk_app.name,
                user_id=req.user_id,
            )

        parts: list[types.Part] = [types.Part.from_text(text=req.prompt)]
        if req.sample_pdf:
            safe_name = Path(req.sample_pdf).name
            pdf_path = SAMPLE_PDFS_DIR / safe_name
            if not pdf_path.exists():
                raise HTTPException(
                    status_code=400,
                    detail=f"Sample PDF '{safe_name}' not found in data/sample_pdfs/.",
                )
            parts.append(
                types.Part.from_bytes(
                    data=pdf_path.read_bytes(),
                    mime_type="application/pdf",
                )
            )

        message = types.Content(role="user", parts=parts)
        tool_names: list[str] = []
        hitl_confirmations: list[dict[str, Any]] = []
        text_chunks: list[str] = []

        t0 = time.perf_counter()
        async for event in runner.run_async(
            user_id=req.user_id,
            session_id=session.id,
            new_message=message,
        ):
            get_fcs = getattr(event, "get_function_calls", None)
            for fc in (get_fcs() if callable(get_fcs) else []) or []:
                tool_names.append(fc.name)
                if fc.name == "adk_request_confirmation":
                    fc_args = dict(fc.args or {})
                    orig = fc_args.get("originalFunctionCall") or {}
                    orig_args = orig.get("args") if isinstance(orig, dict) else {}
                    hitl_confirmations.append(
                        {
                            "tool_name": orig.get("name") if isinstance(orig, dict) else "",
                            "amount_usd": float((orig_args or {}).get("amount_usd", 0.0)),
                            "invoice_id": (orig_args or {}).get("invoice_id"),
                            "customer_id": (orig_args or {}).get("customer_id"),
                        }
                    )
            content = getattr(event, "content", None)
            if content and getattr(content, "parts", None):
                for p in content.parts:
                    if getattr(p, "text", None):
                        text_chunks.append(p.text)

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        updated = await session_service.get_session(
            app_name=adk_app.name,
            user_id=req.user_id,
            session_id=session.id,
        )
        state = dict(getattr(updated, "state", None) or {})
        attr = get_token_attribution()

        logger.info(
            "api_dispute_completed",
            session_id=session.id,
            guardrail_blocked=bool(state.get("guardrail_blocked", False)),
            guardrail_source=str(state.get("guardrail_source", "none")),
            hitl_paused=bool(hitl_confirmations),
            tool_call_count=len(tool_names),
            latency_ms=latency_ms,
        )

        return DisputeResponse(
            session_id=session.id,
            run_version=settings.run_version,
            response_text="\n".join(text_chunks).strip(),
            guardrail_blocked=bool(state.get("guardrail_blocked", False)),
            guardrail_source=str(state.get("guardrail_source", "none")),
            hitl_paused=bool(hitl_confirmations),
            hitl_confirmations=hitl_confirmations,
            issued_memos=get_issued_credit_memos(),
            tool_calls=tool_names,
            model_usage={
                "fast_model": attr["fast_model"],
                "reasoning_model": attr["reasoning_model"],
            },
            latency_ms=latency_ms,
        )

    return fastapi_app


fastapi_app = create_server_app()
