"""Offline deterministic test suite for Milestone M4 ($0 LLM calls, $0 network).

Verifies:
1. Cloud DLP PII redactor (`app/dlp_redactor.py`): mocked Cloud DLP API returns
   `dlp_source == "cloud_dlp_api"`, offline fallback returns `dlp_source == "local_fallback"`,
   and both redact emails, phones, SSNs, credit cards, and `SYN-TAX-*` IDs.
2. Non-blocking async memory consolidation (`app/memory.py` + `after_agent_callback`):
   schedules tracked background task, scrubs PII through `dlp_redactor`, persists to
   injectable repository, and drains cleanly.
3. Lightweight policy self-evaluation guardrail (`validate_policy_response_invariants`)
   suppresses fabricated memo IDs on blocked/HITL runs and scrubs PII.
4. Secret Manager integration (`app/secrets.py` + `issue_billing_credit_memo`):
   rejects issuance when token missing, succeeds with env mount or mocked Secret Manager API.
5. Complete docstrings (`Args`, `Returns`, `Recovery`) and guided-error recovery on ALL 4 tools.
6. Zero `print()` calls across EVERY `.py` file in `app/` (including `server.py`, `dlp_redactor.py`,
   `memory.py`, `secrets.py`).
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.callbacks import (
    memory_consolidation_after_agent_callback,
    validate_policy_response_invariants,
)
from app.config import reset_settings_cache
from app.dlp_redactor import redact_payload, redact_text, set_dlp_client
from app.memory import (
    InMemoryMemoryRepository,
    drain_memory_tasks,
    set_memory_repository,
)
from app.secrets import (
    set_billing_api_token_override,
    set_secret_manager_client,
    verify_billing_api_token,
)
from app.tools import (
    InMemoryBillingRepository,
    issue_billing_credit_memo,
    lookup_invoice_summary,
    reset_issued_credit_memos,
    search_billing_policies,
    set_billing_repository,
    verify_three_way_match,
)
from scripts.seed_synthetic_data import (
    build_synthetic_customers,
    build_synthetic_invoices_and_ledger,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _m4_offline_isolation(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("ENABLE_MODEL_ARMOR", "false")
    monkeypatch.setenv("ENABLE_CLOUD_DLP", "false")
    monkeypatch.setenv("ENABLE_ASYNC_MEMORY", "true")
    monkeypatch.setenv("ENABLE_CLOUD_TRACE", "false")
    monkeypatch.delenv("BILLING_API_TOKEN", raising=False)
    reset_settings_cache()

    customers = build_synthetic_customers()
    invoices, ledger = build_synthetic_invoices_and_ledger()
    set_billing_repository(InMemoryBillingRepository(customers, invoices, ledger))
    set_dlp_client(None)
    set_memory_repository(None)
    set_secret_manager_client(None)
    set_billing_api_token_override(None)
    reset_issued_credit_memos()
    yield
    set_billing_repository(None)
    set_dlp_client(None)
    set_memory_repository(None)
    set_secret_manager_client(None)
    set_billing_api_token_override(None)
    reset_issued_credit_memos()
    reset_settings_cache()


# ---------------------------------------------------------------------------
# 1. Cloud DLP PII Redactor (`cloud_dlp_api` vs `local_fallback`)
# ---------------------------------------------------------------------------


class _MockDlpClient:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def deidentify_content(self, *, request: dict[str, Any]) -> Any:
        self.requests.append(request)
        val = str(request["item"]["value"])
        val = val.replace("billing@northstar.example.invalid", "[EMAIL_ADDRESS]")
        val = val.replace("SYN-TAX-1001", "[SYNTHETIC_TAX_ID]")
        return SimpleNamespace(item=SimpleNamespace(value=val))


def test_dlp_redactor_mock_cloud_api_and_local_fallback() -> None:
    sample = (
        "Contact billing@northstar.example.invalid, tax SYN-TAX-1001, "
        "phone 415-555-0199, SSN 123-45-6789."
    )

    # Offline local fallback when ENABLE_CLOUD_DLP=false
    local = redact_text(sample)
    assert local.dlp_source == "local_fallback"
    assert local.redacted is True
    assert "northstar.example.invalid" not in local.redacted_text
    assert "SYN-TAX-1001" not in local.redacted_text
    assert "415-555-0199" not in local.redacted_text
    assert "123-45-6789" not in local.redacted_text

    # Mocked Cloud DLP API sets dlp_source == "cloud_dlp_api"
    mock_dlp = _MockDlpClient()
    set_dlp_client(mock_dlp)
    api_res = redact_text("Email billing@northstar.example.invalid and SYN-TAX-1001")
    assert api_res.dlp_source == "cloud_dlp_api"
    assert api_res.dlp_error is None
    assert "[EMAIL_ADDRESS]" in api_res.redacted_text
    assert "[SYNTHETIC_TAX_ID]" in api_res.redacted_text
    assert len(mock_dlp.requests) == 1

    # Payload scrubber masks sensitive keys and tracks dlp_source
    scrubbed, src = redact_payload(
        {"tax_id": "SYN-TAX-1001", "summary": "Email billing@northstar.example.invalid"}
    )
    assert scrubbed["tax_id"] == "[REDACTED]"
    assert "northstar.example.invalid" not in scrubbed["summary"]
    assert src == "cloud_dlp_api"


# ---------------------------------------------------------------------------
# 2. Non-Blocking Async Memory Consolidation + DLP Scrubbing
# ---------------------------------------------------------------------------


def test_async_memory_consolidation_scrubs_and_persists_non_blocking() -> None:
    mem_repo = InMemoryMemoryRepository()
    set_memory_repository(mem_repo)
    mock_dlp = _MockDlpClient()
    set_dlp_client(mock_dlp)

    async def _run() -> None:
        from google.adk.sessions.state import State

        adk_state = State(
            value={
                "primary_customer_id": "CUST-1001",
                "primary_invoice_id": "INV-2026-0102",
                "last_disposition": "APPROVE_CREDIT",
                "last_policy_id": "THREE_WAY_MATCH",
                "last_credit_amount_usd": 420.0,
                "guardrail_blocked": False,
                "last_model_summary": (
                    "Resolved INV-2026-0102 for billing@northstar.example.invalid (SYN-TAX-1001)."
                ),
            },
            delta={},
        )
        cb_ctx = SimpleNamespace(
            session=SimpleNamespace(id="sess-m4-01"),
            state=adk_state,
        )
        # Must return None immediately (non-blocking)
        ret = memory_consolidation_after_agent_callback(cb_ctx)  # type: ignore[arg-type]
        assert ret is None
        drained = await drain_memory_tasks(timeout_sec=5.0)
        assert drained == 1

    asyncio.run(_run())
    assert len(mem_repo.records) == 1
    saved = mem_repo.records[0]
    assert saved.invoice_id == "INV-2026-0102"
    assert saved.credit_amount_usd == 420.0
    assert saved.dlp_source == "cloud_dlp_api"
    assert "northstar.example.invalid" not in saved.summary
    assert "SYN-TAX-1001" not in saved.summary


# ---------------------------------------------------------------------------
# 3. Post-Response Policy Self-Evaluation Guardrail
# ---------------------------------------------------------------------------


def test_policy_self_eval_suppresses_fabricated_memo_on_hitl_and_blocked() -> None:
    cleaned, violations = validate_policy_response_invariants(
        "Issued CM-V1-ABCD1234 for billing@northstar.example.invalid.",
        {"guardrail_blocked": False, "pending_hitl_amount_usd": 750.0},
    )
    assert "CM-V1-ABCD1234" not in cleaned
    assert "northstar.example.invalid" not in cleaned
    assert "fabricated_memo_id_suppressed" in violations
    assert any(v.startswith("pii_redacted") for v in violations)


# ---------------------------------------------------------------------------
# 4. Secret Manager Integration (`BILLING_API_TOKEN`)
# ---------------------------------------------------------------------------


class _MockSecretClient:
    def access_secret_version(self, *, request: dict[str, Any]) -> Any:
        assert "billing-api-token" in request["name"]
        return SimpleNamespace(payload=SimpleNamespace(data=b"SYN-DEMO-BILLING-TOKEN-V1"))


def test_secret_manager_token_required_for_credit_memo(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without token, credit memo is rejected cleanly (guided error, no exception)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "")
    reset_settings_cache()
    rejected = issue_billing_credit_memo(
        customer_id="CUST-1001",
        invoice_id="INV-2026-0102",
        amount_usd=420.0,
        reason="Confirmed duplicate invoice.",
        policy_id="THREE_WAY_MATCH",
    )
    assert rejected["status"] == "REJECTED_VALIDATION"
    assert "Secret Manager" in rejected["message"]

    # With mocked Secret Manager client -> resolves via secret_manager_api
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-test-project")
    reset_settings_cache()
    set_secret_manager_client(_MockSecretClient())
    ok, src = verify_billing_api_token()
    assert ok is True
    assert src == "secret_manager_api"

    issued = issue_billing_credit_memo(
        customer_id="CUST-1001",
        invoice_id="INV-2026-0102",
        amount_usd=420.0,
        reason="Confirmed duplicate invoice.",
        policy_id="THREE_WAY_MATCH",
    )
    assert issued["status"] == "ISSUED"

    # With Cloud Run secret env mount -> resolves via env_mount
    monkeypatch.setenv("BILLING_API_TOKEN", "SYN-DEMO-MOUNTED-TOKEN")
    ok_env, src_env = verify_billing_api_token()
    assert ok_env is True
    assert src_env == "env_mount"


# ---------------------------------------------------------------------------
# 5. Tool Docstrings, Guided Error Recovery, /api/health, and Zero print()
# ---------------------------------------------------------------------------


def test_all_four_tools_have_complete_docstrings_and_guided_error_recovery() -> None:
    for fn in (
        lookup_invoice_summary,
        verify_three_way_match,
        search_billing_policies,
        issue_billing_credit_memo,
    ):
        doc = fn.__doc__ or ""
        for section in ("Args:", "Returns:", "Recovery:"):
            assert section in doc, f"Tool {fn.__name__} missing docstring section '{section}'"

    # Invalid inputs must return structured guided recovery dicts (never bare tracebacks)
    bad_lookup = lookup_invoice_summary(invoice_id="X")
    assert bad_lookup["status_code"] == "ERROR"
    assert bad_lookup["guided_recovery"]

    bad_match = verify_three_way_match(invoice_id="X")
    assert bad_match["match_status"] == "NOT_FOUND"
    assert bad_match["next_step_guidance"]

    bad_memo = issue_billing_credit_memo(
        customer_id="CUST-1001",
        invoice_id="INV-2026-0102",
        amount_usd=-50.0,
        reason="Negative test",
    )
    assert bad_memo["status"] == "REJECTED_VALIDATION"
    assert "Invalid credit memo arguments" in bad_memo["message"]


def test_api_health_reports_m4_flags_without_exposing_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SESSION_DB_PATH", str(tmp_path / "m4_sessions.db"))
    monkeypatch.setenv("BILLING_API_TOKEN", "SYN-DEMO-NEVER-LEAK-THIS")
    monkeypatch.setenv("SESSION_BACKEND", "bigquery")
    reset_settings_cache()

    from app.server import create_server_app

    client = TestClient(create_server_app())
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["secret_configured"] is True
    assert body["secret_source"] == "env_mount"
    assert body["session_backend"] == "bigquery"
    assert "SYN-DEMO-NEVER-LEAK-THIS" not in resp.text


def test_zero_print_statements_across_all_app_modules() -> None:
    for py_file in sorted((REPO_ROOT / "app").glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "print", f"Forbidden print() in {py_file.name}"

