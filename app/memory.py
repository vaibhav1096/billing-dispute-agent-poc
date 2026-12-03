"""Non-blocking async memory consolidation with Cloud DLP redaction and BigQuery persistence.

Records resolved vendor-dispute patterns asynchronously via tracked `asyncio.Task`s so
user responses are never delayed. Every payload is scrubbed through `app/dlp_redactor.py`
BEFORE persistence into `billing_agent_poc.vendor_dispute_memories` (serverless on-demand
BigQuery, $0 idle cost). Supports an injectable in-memory repository for offline `pytest`.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from app.config import get_settings
from app.dlp_redactor import redact_text
from app.logging_config import get_logger
from app.observability import traced_span

logger = get_logger("app.memory")


class VendorDisputeMemory(BaseModel):
    """DLP-scrubbed vendor dispute pattern persisted after agent completion."""

    memory_id: str = Field(default_factory=lambda: f"MEM-{uuid.uuid4().hex[:10].upper()}")
    session_id: str
    customer_id: str
    invoice_id: str
    disposition: str
    policy_id: str
    credit_amount_usd: float = 0.0
    guardrail_blocked: bool = False
    summary: str
    dlp_source: Literal["cloud_dlp_api", "local_fallback"] = "local_fallback"
    run_version: str = "v1"
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class MemoryRepository(Protocol):
    """Abstract persistence interface for vendor dispute memories."""

    def save_memory(self, memory: VendorDisputeMemory) -> None:
        """Persist one DLP-scrubbed vendor dispute memory."""


class BigQueryMemoryRepository:
    """Zero-idle-cost serverless BigQuery repository for `vendor_dispute_memories`."""

    def __init__(self, project_id: str, dataset_id: str, table_id: str, location: str) -> None:
        self._project_id = project_id
        self._dataset_id = dataset_id
        self._table_id = table_id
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

    def save_memory(self, memory: VendorDisputeMemory) -> None:
        from google.cloud import bigquery

        full_table = f"{self._project_id}.{self._dataset_id}.{self._table_id}"
        job_config = bigquery.LoadJobConfig(
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
            autodetect=False,
            schema=[
                bigquery.SchemaField("memory_id", "STRING", mode="REQUIRED"),
                bigquery.SchemaField("session_id", "STRING"),
                bigquery.SchemaField("customer_id", "STRING"),
                bigquery.SchemaField("invoice_id", "STRING"),
                bigquery.SchemaField("disposition", "STRING"),
                bigquery.SchemaField("policy_id", "STRING"),
                bigquery.SchemaField("credit_amount_usd", "FLOAT64"),
                bigquery.SchemaField("guardrail_blocked", "BOOL"),
                bigquery.SchemaField("summary", "STRING"),
                bigquery.SchemaField("dlp_source", "STRING"),
                bigquery.SchemaField("run_version", "STRING"),
                bigquery.SchemaField("created_at", "TIMESTAMP"),
            ],
            labels={"datacloud": "antigravity"},
        )
        job = self._get_client().load_table_from_json(
            [memory.model_dump()], full_table, job_config=job_config
        )
        job.result()


class InMemoryMemoryRepository:
    """In-memory repository for $0 offline unit tests."""

    def __init__(self) -> None:
        self.records: list[VendorDisputeMemory] = []

    def save_memory(self, memory: VendorDisputeMemory) -> None:
        self.records.append(memory)


_MEMORY_REPO_OVERRIDE: MemoryRepository | None = None
_DEFAULT_BQ_MEMORY_REPO: BigQueryMemoryRepository | None = None
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def set_memory_repository(repo: MemoryRepository | None) -> None:
    """Inject a custom memory repository (used by offline unit tests)."""
    global _MEMORY_REPO_OVERRIDE
    _MEMORY_REPO_OVERRIDE = repo


def get_memory_repository() -> MemoryRepository | None:
    """Return active memory repository (injected override or BigQuery repository)."""
    global _DEFAULT_BQ_MEMORY_REPO
    if _MEMORY_REPO_OVERRIDE is not None:
        return _MEMORY_REPO_OVERRIDE
    settings = get_settings()
    if not settings.google_cloud_project:
        return None
    if _DEFAULT_BQ_MEMORY_REPO is None:
        _DEFAULT_BQ_MEMORY_REPO = BigQueryMemoryRepository(
            project_id=settings.google_cloud_project,
            dataset_id=settings.bq_dataset,
            table_id=settings.bq_memories_table,
            location=settings.gcp_region,
        )
    return _DEFAULT_BQ_MEMORY_REPO


async def _consolidate_and_persist(raw_payload: dict[str, Any]) -> VendorDisputeMemory | None:
    """Scrub payload via Cloud DLP and persist asynchronously without blocking caller."""
    with traced_span(
        "memory.consolidate_async",
        {"invoice_id": str(raw_payload.get("invoice_id", ""))},
    ):
        try:
            raw_summary = str(raw_payload.get("summary") or "")[:1000]
            dlp_res = await asyncio.to_thread(redact_text, raw_summary)

            memory = VendorDisputeMemory(
                session_id=str(raw_payload.get("session_id") or "unknown"),
                customer_id=str(raw_payload.get("customer_id") or "UNKNOWN"),
                invoice_id=str(raw_payload.get("invoice_id") or "UNKNOWN"),
                disposition=str(raw_payload.get("disposition") or "UNKNOWN"),
                policy_id=str(raw_payload.get("policy_id") or "NONE"),
                credit_amount_usd=float(raw_payload.get("credit_amount_usd") or 0.0),
                guardrail_blocked=bool(raw_payload.get("guardrail_blocked", False)),
                summary=dlp_res.redacted_text,
                dlp_source=dlp_res.dlp_source,
                run_version=str(raw_payload.get("run_version") or get_settings().run_version),
            )

            repo = get_memory_repository()
            if repo is not None:
                await asyncio.to_thread(repo.save_memory, memory)

            logger.info(
                "async_memory_consolidated",
                memory_id=memory.memory_id,
                invoice_id=memory.invoice_id,
                disposition=memory.disposition,
                dlp_source=memory.dlp_source,
                dlp_error=dlp_res.dlp_error,
                persisted=repo is not None,
            )
            return memory
        except Exception as exc:
            logger.warning(
                "async_memory_consolidation_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return None


def schedule_memory_consolidation(raw_payload: dict[str, Any]) -> asyncio.Task[Any] | None:
    """Schedule a tracked non-blocking background task to consolidate vendor dispute memory.

    Holds a strong task reference in `_BACKGROUND_TASKS` until completion so tasks are
    never garbage-collected prematurely. Returns None if async memory is disabled or no
    running event loop exists.
    """
    settings = get_settings()
    if not settings.enable_async_memory:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("async_memory_skipped_no_event_loop")
        return None

    task = loop.create_task(_consolidate_and_persist(raw_payload))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


async def drain_memory_tasks(timeout_sec: float = 10.0) -> int:
    """Await all currently scheduled background memory tasks (useful in tests & shutdown)."""
    pending = list(_BACKGROUND_TASKS)
    if not pending:
        return 0
    await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout_sec)
    return len(pending)

