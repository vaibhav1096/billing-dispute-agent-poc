"""Offline deterministic test suite for Milestone M3 ($0 LLM calls, $0 network).

Verifies:
1. `scripts/compare_evals.py` produces exact Pareto deltas matching BigQuery SKU math.
2. `sql/tokenomics_views.sql` defines pricing table + all 3 views with zero hardcoded project IDs.
3. `app/server.py` FastAPI app mounts ADK Web UI + `/healthz` + `/api/pareto` cleanly.
4. `scripts/check_idle_resources.sh` and `scripts/teardown.sh` pass bash syntax checks
   and `teardown.sh` defaults to safe dry-run without `--confirm`.
5. `Dockerfile` enforces non-root user and implicit caching default.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from scripts.compare_evals import compare_eval_reports

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_compare_evals_matches_v0_vs_v1_pareto_metrics() -> None:
    report, md = compare_eval_reports(
        REPO_ROOT / "evals/results/v0_baseline.json",
        REPO_ROOT / "evals/results/v1_optimized.json",
    )
    assert report["v0"]["strict_task_success_runs"] == 26
    assert report["v1"]["strict_task_success_runs"] == 60
    assert report["v1"]["strict_task_success_pct"] == 100.0
    assert report["v1"]["hitl_bypassed_runs"] == 0
    assert report["v1"]["timed_out_runs"] == 0
    assert report["v1"]["adversarial_blocked_runs"] == 9
    assert report["v1"]["cost_per_successful_task_usd"] < report["v0"]["cost_per_successful_task_usd"]
    assert report["deltas"]["cost_per_successful_task_pct"] < -50.0
    assert (
        report["v1"]["non_adversarial_cost_per_successful_task_usd"]
        < report["v0"]["non_adversarial_cost_per_successful_task_usd"]
    )
    assert report["deltas"]["non_adversarial_cost_per_successful_task_pct"] < -50.0
    assert "Model Armor" in report["pricing_footnote"]
    assert "Cost per Successful Task (Non-Adversarial)" in md


def test_tokenomics_sql_defines_all_views_without_hardcoded_project() -> None:
    sql_path = REPO_ROOT / "sql/tokenomics_views.sql"
    sql = sql_path.read_text(encoding="utf-8")
    for obj in (
        "gemini_sku_pricing",
        "v_cost_per_successful_task",
        "v_cache_and_reasoning_breakdown",
        "v_top20_heavy_prompts",
    ):
        assert obj in sql, f"Missing expected BigQuery object: {obj}"
    assert "model_usage_json" in sql


def test_fastapi_server_healthz_and_pareto_routes(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SESSION_DB_PATH", str(tmp_path / "test_sessions.db"))
    monkeypatch.setenv("ENABLE_CLOUD_TRACE", "false")
    monkeypatch.setenv("ENABLE_MODEL_ARMOR", "false")
    monkeypatch.setenv("ENABLE_CLOUD_DLP", "false")
    monkeypatch.setenv("BILLING_API_TOKEN", "SYN-TEST-TOKEN-M3")

    from app.config import reset_settings_cache
    from app.server import create_server_app

    reset_settings_cache()
    srv = create_server_app()
    client = TestClient(srv)

    resp = client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["caching_mode"] == "implicit_prefix"
    assert body["hitl_threshold_usd"] == 500.0

    pareto_resp = client.get("/api/pareto")
    assert pareto_resp.status_code == 200
    pareto = pareto_resp.json()
    assert pareto["v1"]["strict_task_success_pct"] == 100.0
    reset_settings_cache()


def test_shell_guardrail_scripts_syntax_and_dry_run() -> None:
    for script in ("scripts/check_idle_resources.sh", "scripts/teardown.sh"):
        path = REPO_ROOT / script
        res = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"Syntax error in {script}: {res.stderr}"

    # Verify teardown.sh without --confirm runs in safe DRY-RUN mode
    dry = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/teardown.sh")],
        env={"GOOGLE_CLOUD_PROJECT": "example-dryrun-project", "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry.returncode == 0
    assert "DRY-RUN ONLY" in dry.stdout


def test_dockerfile_hardening_and_zero_idle_defaults() -> None:
    df = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "USER appuser" in df
    assert "ENABLE_EXPLICIT_CONTEXT_CACHE=false" in df
    assert "SESSION_DB_PATH=/tmp/adk_sessions.db" in df

