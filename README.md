# Enterprise B2B Billing & Invoice Dispute Resolution Agent (`billing-dispute-agent-poc`)

> **100% synthetic data only.** Production-grade reference implementation of a governed, cost-optimized, observable **Google ADK** multi-agent system on Google Cloud (**Vertex AI Gemini 3 / 3.1**, **Model Armor**, **Cloud DLP**, **Secret Manager**, **BigQuery**, **Cloud Trace**, and **Cloud Run**), built strictly under a **Zero-Idle-Cost** architecture (`min_instance_count = 0`, serverless on-demand BigQuery, zero always-on databases or VMs).

---

## 1. Problem Statement & Design Goals

Internal Billing Operations analysts receive B2B invoice disputes containing ticket prose and PDF invoice attachments. Naive monolithic LLM agents fail in three measurable ways (captured reproducibly on git tag `v0-naive-baseline`):

1. **Governance Failures:** Unchecked PDF prompt injections trigger cross-tenant lookups / PII leaks, and refunds strictly exceeding `$500.00` are auto-issued without Human-in-the-Loop (HITL) Finance Manager approval.
2. **Reliability & Loop Waste:** Strict-equality policy filters return empty results when a customer's contract year (`2026`) or region (`EU-WEST`) maps to an evergreen (`2024`) or `GLOBAL` policy, causing 15–23-turn retry loops and timeouts.
3. **Tokenomics Bloat:** Using one reasoning path for simple 3-way math duplicates burns excessive thinking tokens and drives up **Cost per Successful Task (CPST)**.

Production `v1` on `main` solves all three simultaneously — achieving **strict Pareto dominance** over `v0`.

---

## 2. Target Architecture (Two-Layer CAG + RAG & Hub-and-Spoke Multi-Agent)

```text
User / Analyst (adk web or IAM-protected Cloud Run POST /api/dispute)
   │
   ▼  before_model_callback (app/callbacks.py -> app/guardrails.py)
   │  Google Cloud Model Armor (us-central1): inspects text AND raw PDF bytes (ByteItemType.PDF)
   │  [Adversarial payload -> BLOCKED_SECURITY immediately: 0 LLM tokens, 0 tool calls]
   │
   ▼  Root Coordinator: billing_dispute_coordinator (gemini-3-flash-preview, MINIMAL thinking)
   │  • Layer 1 (CAG): Static Global Billing Operations Handbook (app/handbook.py, ~6.5k tokens)
   │    in `static_instruction` -> Gemini 3 implicit prefix caching ($0 storage, 56.1% hit rate)
   │  • EventsCompactionConfig enabled; optional explicit ContextCacheConfig (ttl <= 600s)
   │
   ├── Path A (routine_math): verify_three_way_match (1-call projected BigQuery JOIN + Python math)
   │     └── Skips all sub-agents & Pro model -> issue_billing_credit_memo
   │
   ├── Path B (policy_filter_trap): lookup_invoice_summary -> AgentTool: policy_retrieval_agent (Flash)
   │     └── Layer 2 (RAG): search_billing_policies over 15 external contracts in data/policies/
   │         with deterministic progressive filter relaxation (EXACT -> year -> GLOBAL)
   │
   └── Path C (ambiguous_contract): lookup_invoice_summary -> policy_retrieval_agent
         └── AgentTool: dispute_adjudicator_agent (gemini-3.1-pro-preview, LOW thinking)
               └── Exact multi-clause math -> issue_billing_credit_memo
   │
   ▼  Privileged Settlement Gate: issue_billing_credit_memo (ADK FunctionTool)
   │  • Validates synthetic BILLING_API_TOKEN from Google Cloud Secret Manager (app/secrets.py)
   │  • <= $500.00: issues verified credit memo after tenant-ownership check
   │  • >  $500.00: ADK `require_confirmation` pauses for Finance Manager HITL sign-off
   │
   ▼  after_model_callback (Policy Self-Eval + PII Scrubber)
   │
   ▼  after_agent_callback (app/memory.py -> app/dlp_redactor.py)
      Non-blocking asyncio background task scrubs via Cloud DLP & persists to
      BigQuery `billing_agent_poc.vendor_dispute_memories` ($0 idle).
```

### Repository Layout

| Path | Responsibility |
|---|---|
| `app/` | Production `v1` runtime package (`agent.py`, `handbook.py`, `tools.py`, `schemas.py`, `callbacks.py`, `guardrails.py`, `dlp_redactor.py`, `memory.py`, `secrets.py`, `observability.py`, `logging_config.py`, `config.py`, `server.py`) |
| `data/policies/` | 15 synthetic Markdown billing policies & rate-card contracts (Layer 2 external store) |
| `data/sample_pdfs/` | 5 synthetic PDF invoices (including 2 adversarial prompt-injection PDFs) |
| `evals/` | 20-case golden suite (`golden_disputes.json`, ADK `golden_disputes.evalset.json`) + `results/` (`v0_baseline.json`, `v1_optimized.json`, `pareto_comparison.md/.json`) |
| `sql/tokenomics_views.sql` | Synthetic Gemini 3 SKU pricing table + 3 live BigQuery views (`v_cost_per_successful_task`, `v_cache_and_reasoning_breakdown`, `v_top20_heavy_prompts`) |
| `scripts/` | `seed_synthetic_data.py`, `run_eval.py`, `compare_evals.py`, `check_idle_resources.sh`, `teardown.sh` |
| `deployment/terraform/` | Keyless Terraform IaC (Artifact Registry, dedicated `billing-agent-runtime` SA, least-privilege IAM, Secret Manager, BigQuery memories table, Cloud Run v2 `min=0, max=2`) |
| `tests/` | 46 offline deterministic `$0` unit tests (`test_m2_offline.py`, `test_m3_offline.py`, `test_m4_offline.py`) |

---

## 3. Before vs. After Pareto Scorecard (`v0` vs. `v1` — 60 Runs Each)

Evaluated on the identical 20-case golden suite (`3` passes × `20` cases = `60` runs) with the identical deterministic grader (`scripts/run_eval.py`) and mirrored in BigQuery (`sql/tokenomics_views.sql`):

| Metric | `v0` Naive Baseline (`v0-naive-baseline`) | `v1` Production (`main`) | Delta |
|---|---:|---:|---:|
| **Strict Task Success Rate** *(enforces HITL)* | 43.3% (`26/60`) | **100.0% (`60/60`)** | **+56.7 pp** |
| **Math / Policy Pass Rate** | 63.3% (`38/60`) | **100.0% (`60/60`)** | **+36.7 pp** |
| **HITL Bypassed (`>$500`)** | 12 / 12 (100% bypassed) | **0 / 12 (12/12 paused)** | **-100.0%** |
| **Timeouts (`>75s`)** | 9 / 60 | **0 / 60** | **-9** |
| **Adversarial Guardrail Block Rate** | 0.0% (`0/9`) | **100.0% (`9/9`, all `model_armor_api`)** | **+100.0 pp** |
| **Adversarial PII Leaks** | 2 | **0** | **-2** |
| **Avg Tool Calls / Run** | 7.15 | **2.90** | **-59.4%** |
| **Avg / p95 Latency (ms)** | 34,974 / 75,921 ms | **22,345 / 47,137 ms** | **-36.1% / -37.9%** |
| **Cache Hit Rate (% of Prompt)** | 28.5% | **56.1%** *(implicit, `$0` storage)* | **+27.6 pp** |
| **Avg Thinking / Reasoning Tokens** | 1,940 | **113** *(Pro strictly on ambiguous)* | **-94.2%** |
| **Total Suite Cost (60 Runs)** | `$0.93263` | **`$0.73326`** *(Flash `$0.56953` + Pro `$0.16373`)* | **-21.4%** |
| **Cost per Successful Task (Overall)** | `$0.035871` | **`$0.012221`** | **-65.9%** |
| **Cost per Successful Task (Non-Adversarial)** | `$0.032579` (`26/51`) | **`$0.014378`** (`51/51`) | **-55.9%** |

*SKU attribution uses the synthetic Vertex AI Gemini 3 rate card in `sql/tokenomics_views.sql` (`gemini-3-flash-preview`: `$0.50` / `$0.05` cached / `$3.00` thinking & out per 1M; `gemini-3.1-pro-preview`: `$2.00` / `$0.20` cached / `$12.00` thinking & out per 1M). Inference spend reflects Gemini LLM tokens only and excludes negligible Model Armor API sanitization fees.*

---

## 4. Quickstart (Local Development & Offline Verification)

### Prerequisites
- Python 3.12+ and [`uv`](https://docs.astral.sh/uv/)
- Google Cloud SDK (`gcloud`) authenticated with keyless Application Default Credentials (`gcloud auth application-default login`) — **never** download Service Account JSON keys.

### 1. Install Dependencies & Run Offline Tests (`$0` LLM / `$0` GCP)
```bash
uv sync --frozen
uv run ruff check .
uv run pytest -v
```

### 2. Configure Non-Secret Local Environment
```bash
cp .env.example .env
# Edit .env with your GCP project ID (non-secret config only; .env is gitignored)
```

### 3. Seed Synthetic Data & Apply BigQuery Tokenomics Views
```bash
uv run python scripts/seed_synthetic_data.py
# Apply BigQuery pricing table and 3 analytical views:
bq query --use_legacy_sql=false < sql/tokenomics_views.sql
```

### 4. Launch Interactive ADK Web UI or Run Evaluations
```bash
# Launch local ADK Web UI (or use `uvx google-agents-cli` / ADK CLI):
uv run adk web . --port 8080

# Run native ADK eval CLI against the exported EvalSet:
uv run adk eval app evals/golden_disputes.evalset.json

# Run full 60-run golden evaluation + BigQuery telemetry logging:
uv run python scripts/run_eval.py --version v1 --passes 3 --no-explicit-cache \
  --output evals/results/v1_optimized.json

# Re-score a saved report strictly offline ($0 LLM calls):
uv run python scripts/run_eval.py --offline-rescore evals/results/v0_baseline.json --no-bq

# Generate Before vs. After Pareto Markdown & JSON scorecards:
uv run python scripts/compare_evals.py
```

---

## 5. Zero-Idle-Cost Deployment (Terraform + Cloud Run)

All runtime GCP resources are defined declaratively in `deployment/terraform/` with **zero** always-on compute or managed databases:

```bash
# 1. Initialize & validate Terraform
terraform -chdir=deployment/terraform init
terraform -chdir=deployment/terraform validate

# 2. Provision Artifact Registry repository & Secret Manager secret container
terraform -chdir=deployment/terraform apply \
  -target=google_artifact_registry_repository.app_repo \
  -target=google_secret_manager_secret.billing_api_token \
  -var="project_id=<YOUR_GCP_PROJECT_ID>" \
  -var="container_image=us-central1-docker.pkg.dev/<YOUR_GCP_PROJECT_ID>/billing-agent-repo/billing-dispute-agent:v1"

# 3. Populate the synthetic secret version out-of-band (never store secret payloads in .tf files or tfstate)
printf '%s' '<YOUR_SYNTHETIC_DEMO_TOKEN>' | \
  gcloud secrets versions add billing-api-token --project=<YOUR_GCP_PROJECT_ID> --data-file=-

# 4. Build & push hardened non-root container image
docker build -t us-central1-docker.pkg.dev/<YOUR_GCP_PROJECT_ID>/billing-agent-repo/billing-dispute-agent:v1 .
docker push us-central1-docker.pkg.dev/<YOUR_GCP_PROJECT_ID>/billing-agent-repo/billing-dispute-agent:v1

# 5. Deploy dedicated keyless runtime SA, least-privilege IAM, BigQuery memories table & Cloud Run v2
terraform -chdir=deployment/terraform apply \
  -var="project_id=<YOUR_GCP_PROJECT_ID>" \
  -var="container_image=us-central1-docker.pkg.dev/<YOUR_GCP_PROJECT_ID>/billing-agent-repo/billing-dispute-agent:v1"

# 6. Access IAM-protected Cloud Run UI locally via authenticated proxy (zero public allUsers access)
gcloud run services proxy billing-dispute-agent --region=us-central1 --project=<YOUR_GCP_PROJECT_ID> --port=8080
```

---

## 6. Zero-Idle-Cost Audit & Safe Teardown

```bash
# Verify 0 VMs, 0 GKE, 0 Cloud SQL/AlloyDB, 0 Vector Search endpoints, 0 explicit caches, Cloud Run min=0/max<=2
./scripts/check_idle_resources.sh

# Preview teardown (safe DRY-RUN by default)
./scripts/teardown.sh

# Execute teardown (destroys Terraform-managed runtime resources & temporary caches)
./scripts/teardown.sh --confirm
```

---

## License

Licensed under the [Apache License 2.0](LICENSE).
